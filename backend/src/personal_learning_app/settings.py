from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

BACKEND_DIR = Path(__file__).resolve().parents[2]
EXAMPLE_PASSWORDS = {"change-me-admin-password", "change-me-app-password"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", hide_input_in_errors=True)

    app_env: Literal["production", "development", "test"] = "production"
    app_origin: str = "http://localhost:18080"
    postgres_db: str = Field(default="personal_learning", min_length=1)
    app_db_user: str = Field(default="personal_learning", pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    app_db_password: SecretStr
    db_host: str = Field(default="db", min_length=1)
    db_port: int = Field(default=5432, ge=1, le=65535)
    knowledge_export_dir: Path = Path("/data/knowledge-export")

    @field_validator("app_origin")
    @classmethod
    def validate_origin(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname not in {"localhost", "127.0.0.1"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or any(char.isspace() for char in value)
        ):
            raise ValueError("must be a single loopback origin")
        if parsed.netloc.endswith(":") or (
            parsed.port is not None and not 1 <= parsed.port <= 65535
        ):
            raise ValueError("invalid origin port")
        port = parsed.port
        default_port = 80 if parsed.scheme == "http" else 443
        suffix = f":{port}" if port is not None and port != default_port else ""
        return f"{parsed.scheme}://{parsed.hostname}{suffix}"

    @field_validator("app_db_password")
    @classmethod
    def validate_password(cls, value: SecretStr) -> SecretStr:
        password = value.get_secret_value()
        if (
            not password
            or password in EXAMPLE_PASSWORDS
            or password.startswith("change-me-")
            or any(c in password for c in "\r\n\x00")
        ):
            raise ValueError("a non-example, single-line database password is required")
        return value

    @field_validator("app_db_user")
    @classmethod
    def validate_app_role(cls, value: str) -> str:
        if value == "postgres" or value.startswith("pg_"):
            raise ValueError("a dedicated application role is required")
        return value

    @field_validator("knowledge_export_dir")
    @classmethod
    def validate_export_dir(cls, value: Path) -> Path:
        if not value.is_dir():
            raise ValueError("an existing export directory is required")
        return value

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.app_db_user,
            password=self.app_db_password.get_secret_value(),
            host=self.db_host,
            port=self.db_port,
            database=self.postgres_db,
        )


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as error:
        fields = sorted({str(item["loc"][0]) for item in error.errors(include_input=False)})
        raise RuntimeError("Invalid configuration fields: " + ", ".join(fields)) from None
