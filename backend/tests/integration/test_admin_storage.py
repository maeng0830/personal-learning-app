import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import monotonic, sleep

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from personal_learning_app.auth import (
    PASSWORD_HASH,
    AdminCredential,
    AdminError,
    AdminSession,
    initialize_admin,
    reset_password,
)
from personal_learning_app.learning_models import Base

pytestmark = pytest.mark.integration
PASSWORD = "test-only-original-password"
NEW_PASSWORD = "test-only-replacement-password"


def credentials(engine):
    with Session(engine) as session:
        credential = session.get(AdminCredential, 1)
        return (
            credential.password_hash,
            credential.credential_version,
            credential.created_at,
            credential.updated_at,
        )


def add_sessions(engine):
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        for token in (b"test-session-one", b"test-session-two"):
            session.add(
                AdminSession(
                    token_hash=sha256(token).digest(),
                    admin_id=1,
                    credential_version=1,
                    csrf_token="test-only-csrf",
                    created_at=now,
                    expires_at=now + timedelta(days=7),
                )
            )


@pytest.mark.fresh_database
def test_initialization_is_singleton_and_persists(migrated_engine, migration_command):
    initialize_admin(migrated_engine, PASSWORD)
    original = credentials(migrated_engine)
    assert PASSWORD_HASH.verify(PASSWORD, original[0])
    assert original[1] == 1
    assert original[2].utcoffset() == timedelta(0)
    with pytest.raises(AdminError, match="이미 설정"):
        initialize_admin(migrated_engine, NEW_PASSWORD)
    subprocess.run(migration_command, check=True, capture_output=True, timeout=45)
    migrated_engine.dispose()
    assert credentials(migrated_engine) == original


def test_concurrent_initialization_has_exactly_one_winner(migrated_engine):
    def initialize(password):
        try:
            initialize_admin(migrated_engine, password)
            return password
        except AdminError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(initialize, (PASSWORD, NEW_PASSWORD)))
    winners = [password for password in results if password is not None]
    assert len(winners) == 1
    encoded, version, *_ = credentials(migrated_engine)
    assert version == 1
    assert PASSWORD_HASH.verify(winners[0], encoded)


@pytest.mark.fresh_database
def test_reset_replaces_hash_invalidates_all_sessions_and_preserves_business_data(migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    original = credentials(migrated_engine)
    add_sessions(migrated_engine)
    with migrated_engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE business_fixture (id integer PRIMARY KEY, value text NOT NULL)")
        )
        connection.execute(text("INSERT INTO business_fixture VALUES (1, 'preserve-me')"))
    reset_password(migrated_engine, NEW_PASSWORD)
    encoded, version, created, updated = credentials(migrated_engine)
    assert PASSWORD_HASH.verify(NEW_PASSWORD, encoded)
    assert not PASSWORD_HASH.verify(PASSWORD, encoded)
    assert version == 2 and created == original[2] and updated >= original[3]
    with Session(migrated_engine) as session:
        assert session.scalars(select(AdminSession)).all() == []
        assert (
            session.execute(text("SELECT value FROM business_fixture")).scalar_one()
            == "preserve-me"
        )


def test_reset_without_admin_fails_without_creating_one(migrated_engine):
    with pytest.raises(AdminError, match="먼저 init"):
        reset_password(migrated_engine, NEW_PASSWORD)
    with Session(migrated_engine) as session:
        assert session.get(AdminCredential, 1) is None


@pytest.mark.fresh_database
def test_failed_session_deletion_rolls_back_password_version_and_sessions(migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    original = credentials(migrated_engine)
    add_sessions(migrated_engine)
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION reject_session_delete() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'test rollback'; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER reject_session_delete BEFORE DELETE ON admin_sessions "
                "FOR EACH ROW EXECUTE FUNCTION reject_session_delete()"
            )
        )
    with pytest.raises(DBAPIError):
        reset_password(migrated_engine, NEW_PASSWORD)
    assert credentials(migrated_engine) == original
    with Session(migrated_engine) as session:
        assert len(session.scalars(select(AdminSession)).all()) == 2


def test_reset_waits_for_admin_row_lock(migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    with migrated_engine.connect() as blocker, ThreadPoolExecutor(max_workers=1) as executor:
        blocker.execute(text("SELECT id FROM admin_credentials WHERE id=1 FOR SHARE"))
        future = executor.submit(reset_password, migrated_engine, NEW_PASSWORD)
        try:
            deadline = monotonic() + 2
            waiting = False
            while monotonic() < deadline:
                blocker.execute(text("SELECT pg_stat_clear_snapshot()"))
                waiting = blocker.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                        "AND wait_event_type='Lock' AND query LIKE '%admin_credentials%')"
                    )
                ).scalar_one()
                if waiting:
                    break
                assert not future.done(), "Reset did not wait for the administrator lock"
                sleep(0.02)
            assert waiting
        finally:
            blocker.rollback()
        future.result(timeout=5)
    assert credentials(migrated_engine)[1] == 2


@pytest.mark.parametrize(
    "column, value", [("id", 2), ("credential_version", 0), ("password_hash", None)]
)
def test_database_rejects_invalid_administrator_rows(migrated_engine, column, value):
    values = dict(id=1, password_hash="test-only-hash", credential_version=1)
    values[column] = value
    with Session(migrated_engine) as session, pytest.raises(IntegrityError):
        with session.begin():
            session.add(AdminCredential(**values))


def test_migration_metadata_and_session_constraints(migrated_engine):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    with migrated_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    assert inspect(migrated_engine).get_indexes("admin_sessions")[0]["column_names"] == [
        "expires_at"
    ]
    initialize_admin(migrated_engine, PASSWORD)
    now = datetime.now(UTC)
    valid = dict(
        token_hash=b"t" * 32,
        admin_id=1,
        credential_version=1,
        csrf_token="test-csrf",
        created_at=now,
        expires_at=now + timedelta(days=7),
    )
    for column, value in [
        ("token_hash", b"short"),
        ("admin_id", 2),
        ("credential_version", 0),
        ("expires_at", now),
        ("csrf_token", None),
    ]:
        with Session(migrated_engine) as session, pytest.raises(IntegrityError):
            with session.begin():
                session.add(AdminSession(**(valid | {column: value})))
