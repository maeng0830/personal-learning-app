from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from time import monotonic, sleep

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session

from personal_learning_app.auth import (
    PASSWORD_HASH,
    AdminSession,
    AuthError,
    LoginLimit,
    initialize_admin,
    login,
    logout,
    reset_password,
    session_status,
)

pytestmark = pytest.mark.integration
PASSWORD = "test-only-concurrent-password"
NEW_PASSWORD = "test-only-new-concurrent-password"


def test_concurrent_login_has_at_most_five_hashes_and_sessions(migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)

    def attempt(_):
        try:
            login(migrated_engine, PASSWORD, None)
            return 200
        except AuthError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(attempt, range(8)))
    assert results.count(200) == 5 and results.count(429) == 3
    with Session(migrated_engine) as session:
        assert session.get(LoginLimit, 1).attempt_count == 5
        assert session.scalar(select(func.count()).select_from(AdminSession)) == 5


def test_reset_during_hash_verification_prevents_session_issuance(migrated_engine, monkeypatch):
    initialize_admin(migrated_engine, PASSWORD)
    entered, release = Event(), Event()
    verify = PASSWORD_HASH.verify

    def delayed_verify(password, encoded):
        entered.set()
        assert release.wait(5), "Verification was not released"
        return verify(password, encoded)

    monkeypatch.setattr(PASSWORD_HASH, "verify", delayed_verify)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(login, migrated_engine, PASSWORD, None)
        try:
            assert entered.wait(5)
            assert migrated_engine.pool.checkedout() == 0
            reset_password(migrated_engine, NEW_PASSWORD)
        finally:
            release.set()
        with pytest.raises(AuthError) as error:
            future.result(timeout=5)
        assert error.value.status == 401
    with Session(migrated_engine) as session:
        assert session.scalar(select(func.count()).select_from(AdminSession)) == 0


def test_logout_holds_admin_lock_until_its_transaction_commits(migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    token, payload = login(migrated_engine, PASSWORD, None)
    entered, release = Event(), Event()

    def pause_delete(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM admin_sessions") and not entered.is_set():
            entered.set()
            assert release.wait(5), "Logout was not released"

    event.listen(migrated_engine, "before_cursor_execute", pause_delete)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            signing_out = executor.submit(logout, migrated_engine, token, payload["csrf_token"])
            try:
                assert entered.wait(5)
                resetting = executor.submit(reset_password, migrated_engine, NEW_PASSWORD)
                deadline = monotonic() + 2
                waiting = False
                with migrated_engine.connect().execution_options(
                    isolation_level="AUTOCOMMIT"
                ) as observer:
                    while monotonic() < deadline:
                        waiting = observer.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND wait_event_type='Lock' "
                                "AND query LIKE '%admin_credentials%')"
                            )
                        ).scalar_one()
                        if waiting:
                            break
                        assert not resetting.done()
                        sleep(0.02)
                assert waiting
            finally:
                release.set()
            signing_out.result(timeout=5)
            resetting.result(timeout=5)
    finally:
        event.remove(migrated_engine, "before_cursor_execute", pause_delete)
    assert session_status(migrated_engine, token)["authenticated"] is False


def test_logout_waiting_behind_reset_cannot_use_revoked_session(migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    token, payload = login(migrated_engine, PASSWORD, None)
    with migrated_engine.begin() as blocker, ThreadPoolExecutor(max_workers=1) as executor:
        blocker.execute(text("SELECT id FROM admin_credentials WHERE id=1 FOR UPDATE"))
        future = executor.submit(logout, migrated_engine, token, payload["csrf_token"])
        blocker.execute(
            text("UPDATE admin_credentials SET credential_version=credential_version+1")
        )
        blocker.execute(text("DELETE FROM admin_sessions"))
        blocker.commit()
        with pytest.raises(AuthError) as error:
            future.result(timeout=5)
        assert error.value.status == 401
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, sha256(token.encode()).digest()) is None
