"""Persist the single administrator login attempt window."""

import sqlalchemy as sa
from alembic import op

revision = "0003_login_limits"
down_revision = "0002_admin_credentials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_login_limits",
        sa.Column("id", sa.SmallInteger(), nullable=False, autoincrement=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="auth_login_limits_singleton"),
        sa.CheckConstraint("attempt_count BETWEEN 0 AND 5", name="auth_login_limits_attempts"),
    )


def downgrade() -> None:
    op.drop_table("auth_login_limits")
