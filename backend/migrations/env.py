from alembic import context
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from personal_learning_app.db import MIGRATION_LOCK_ID
from personal_learning_app.knowledge_models import Base
from personal_learning_app.settings import load_settings

if context.is_offline_mode():
    raise RuntimeError("Offline migrations are not supported")

engine = create_engine(
    load_settings().database_url,
    poolclass=NullPool,
    hide_parameters=True,
    connect_args={
        "connect_timeout": 3,
        "options": "-c lock_timeout=30000",
        "application_name": "personal-learning-migration",
    },
)
try:
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK_ID})
        connection.commit()
        try:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
        finally:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_ID})
            connection.commit()
finally:
    engine.dispose()
