import logging

from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from personal_learning_app.settings import BACKEND_DIR, Settings

logger = logging.getLogger(__name__)
MIGRATION_LOCK_ID = 0x504C415F4D494752  # PLA_MIGR


class Database:
    def __init__(self, settings: Settings):
        self.engine = create_engine(
            settings.database_url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=0,
            pool_timeout=5,
            hide_parameters=True,
            connect_args={"connect_timeout": 3, "options": "-c statement_timeout=3000"},
        )
        self.heads = tuple(ScriptDirectory(str(BACKEND_DIR / "migrations")).get_heads())
        if len(self.heads) != 1:
            raise RuntimeError("Exactly one migration head is required")

    def readiness_code(self) -> str | None:
        try:
            with self.engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                current = MigrationContext.configure(connection).get_current_heads()
                if tuple(current) != self.heads:
                    return "SCHEMA_NOT_READY"
        except SQLAlchemyError:
            logger.warning("database_unavailable")
            return "DATABASE_UNAVAILABLE"
        return None
