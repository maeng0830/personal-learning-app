import os
import sys

import pytest
from database_support import DatabaseIsolationError, DatabasePreparation
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from personal_learning_app.auth import initialize_admin
from personal_learning_app.main import create_app
from personal_learning_app.settings import BACKEND_DIR, Settings


@pytest.fixture
def database_settings():
    if os.environ.get("APP_ENV") != "test":
        pytest.fail("Integration tests require APP_ENV=test")
    settings = Settings()
    if not settings.postgres_db.startswith("pla_test_"):
        pytest.fail("Refusing to reset a database without the pla_test_ prefix")
    return settings


@pytest.fixture(scope="session")
def database_preparation():
    return DatabasePreparation()


@pytest.fixture
def database_engine(database_settings, database_preparation, migration_command, request):
    engine = create_engine(database_settings.database_url, hide_parameters=True)
    migrated = "migrated_engine" in request.fixturenames
    fresh = bool(request.node.get_closest_marker("fresh_database")) or not migrated
    prepared = False
    try:
        try:
            database_preparation.start(engine, migration_command, fresh=fresh, migrated=migrated)
            prepared = True
        except Exception as error:
            reason = (
                str(error) if isinstance(error, DatabaseIsolationError) else type(error).__name__
            )
            pytest.exit(f"Database preparation failed ({reason}); refusing tests", 1)
        yield engine
    finally:
        try:
            if prepared:
                try:
                    database_preparation.finish(engine, fresh=fresh)
                except Exception as error:
                    reason = (
                        str(error)
                        if isinstance(error, DatabaseIsolationError)
                        else type(error).__name__
                    )
                    pytest.exit(f"Database isolation failed ({reason}); refusing tests", 1)
        finally:
            engine.dispose()


@pytest.fixture
def migration_command():
    return [
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(BACKEND_DIR / "alembic.ini"),
        "upgrade",
        "head",
    ]


@pytest.fixture
def migrated_engine(database_engine):
    return database_engine


@pytest.fixture
def knowledge_client(database_settings, migrated_engine, frontend_dist, tmp_path):
    settings = database_settings.model_copy(update={"knowledge_export_dir": tmp_path})
    with TestClient(
        create_app(settings, frontend_dist, start_worker=False),
        base_url=settings.app_origin,
        headers={"Origin": settings.app_origin},
    ) as client:
        yield client


@pytest.fixture
def signed_in(knowledge_client, migrated_engine):
    password = "test-only-knowledge-api-password"
    initialize_admin(migrated_engine, password)
    response = knowledge_client.post("/api/v1/auth/login", json={"password": password})
    assert response.status_code == 200
    knowledge_client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return knowledge_client
