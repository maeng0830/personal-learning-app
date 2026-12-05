import subprocess
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from personal_learning_app.db import MIGRATION_LOCK_ID
from personal_learning_app.learning_models import Base
from personal_learning_app.main import create_app

pytestmark = pytest.mark.integration


def test_unversioned_database_is_not_ready_and_get_does_not_initialize(
    database_settings, database_engine, frontend_dist
):
    with TestClient(
        create_app(database_settings, frontend_dist), base_url="http://localhost"
    ) as client:
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json()["code"] == "SCHEMA_NOT_READY"
        assert inspect(database_engine).get_table_names() == []


@pytest.mark.fresh_database
def test_migration_is_explicit_idempotent_and_readiness_is_read_only(
    database_settings, migrated_engine, migration_command, frontend_dist
):
    subprocess.run(migration_command, check=True, capture_output=True, timeout=45)
    with TestClient(
        create_app(database_settings, frontend_dist), base_url="http://localhost"
    ) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get("/health/ready").status_code == 200
    assert set(inspect(migrated_engine).get_table_names()) == set(Base.metadata.tables) | {
        "alembic_version"
    }
    with migrated_engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM admin_credentials")).scalar_one() == 0
    with migrated_engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'future_revision'"))
    with TestClient(
        create_app(database_settings, frontend_dist), base_url="http://localhost"
    ) as client:
        assert client.get("/health/ready").json()["code"] == "SCHEMA_NOT_READY"


def test_app_database_role_has_no_cluster_administration_privileges(migrated_engine):
    with migrated_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles "
                "WHERE rolname=current_user"
            )
        ).one()
        assert tuple(row) == (False, False, False)


def test_pool_recovers_a_terminated_connection(database_settings, migrated_engine, frontend_dist):
    app = create_app(database_settings, frontend_dist)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/health/ready").status_code == 200
        with app.state.database.engine.connect() as connection:
            pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
        with migrated_engine.connect() as connection:
            assert connection.execute(
                text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}
            ).scalar_one()
        assert client.get("/health/ready").status_code == 200


def test_migration_waits_for_advisory_lock(database_engine, migration_command):
    with database_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as blocker:
        blocker.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_ID})
        process = subprocess.Popen(
            migration_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        try:
            deadline = monotonic() + 10
            waiting = False
            while monotonic() < deadline:
                waiting = blocker.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE application_name='personal-learning-migration' "
                        "AND wait_event_type='Lock' AND wait_event='advisory')"
                    )
                ).scalar_one()
                if waiting:
                    break
                assert process.poll() is None, "Migration exited without waiting for the lock"
                sleep(0.05)
            assert waiting, "Migration did not wait on the database advisory lock"
            blocker.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_ID})
            process.communicate(timeout=15)
            assert process.returncode == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
            blocker.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_ID})
