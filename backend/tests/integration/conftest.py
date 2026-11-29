import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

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


@pytest.fixture
def database_engine(database_settings):
    engine = create_engine(database_settings.database_url, hide_parameters=True)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    try:
        yield engine
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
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
def migrated_engine(database_engine, migration_command):
    subprocess.run(migration_command, check=True, capture_output=True, text=True, timeout=45)
    return database_engine


@pytest.fixture
def knowledge_client(database_settings, migrated_engine, frontend_dist, tmp_path):
    settings = database_settings.model_copy(update={"knowledge_export_dir": tmp_path})
    with TestClient(
        create_app(settings, frontend_dist),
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
