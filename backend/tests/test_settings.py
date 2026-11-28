from pathlib import Path

import pytest
from pydantic import ValidationError

from personal_learning_app.settings import Settings, load_settings


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.com:18080",
        "http://localhost.evil.test",
        "http://user@localhost:18080",
        "http://localhost:18080/private",
        "http://localhost:18080?token=secret",
        "http://localhost:18080#fragment",
        "http://localhost:",
        "http://localhost:70000",
        "http://localhost:18080\n",
    ],
)
def test_rejects_unsafe_origin(origin: str, tmp_path: Path):
    with pytest.raises(ValidationError):
        Settings(app_origin=origin, app_db_password="test-secret", knowledge_export_dir=tmp_path)


def test_normalizes_browser_origin(tmp_path: Path):
    settings = Settings(
        app_origin="http://LOCALHOST:80/",
        app_db_password="test-secret",
        knowledge_export_dir=tmp_path,
    )
    assert settings.app_origin == "http://localhost"


@pytest.mark.parametrize("password", ["", "change-me-app-password", "line\nbreak"])
def test_rejects_invalid_database_password(password: str, tmp_path: Path):
    with pytest.raises(ValidationError):
        Settings(app_db_password=password, knowledge_export_dir=tmp_path)


def test_database_url_preserves_reserved_characters(tmp_path: Path):
    password = "valid :@/$%password"
    settings = Settings(app_db_password=password, knowledge_export_dir=tmp_path)
    assert settings.database_url.password == password
    assert password not in repr(settings)


@pytest.mark.parametrize("role", ["postgres", "pg_monitor", "invalid-role"])
def test_rejects_admin_or_invalid_application_role(role: str, tmp_path: Path):
    with pytest.raises(ValidationError):
        Settings(app_db_user=role, app_db_password="test-secret", knowledge_export_dir=tmp_path)


def test_configuration_error_does_not_include_input(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DB_PORT", "sensitive-invalid-input")
    monkeypatch.setenv("APP_DB_PASSWORD", "private-database-password")
    monkeypatch.setenv("KNOWLEDGE_EXPORT_DIR", str(tmp_path))
    with pytest.raises(RuntimeError) as error:
        load_settings()
    assert "db_port" in str(error.value)
    assert "sensitive-invalid-input" not in str(error.value)
    assert "private-database-password" not in str(error.value)
