"""재계산 작업과 복원 보류 필드를 추가합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0013_learning_replay"
down_revision = "0012_learning_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "learning_replay_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'QUEUED'"), nullable=False),
        sa.Column("target_source_version", sa.BigInteger(), nullable=True),
        sa.Column("execution_token", sa.Uuid(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "next_run_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("recovery_epoch", sa.Uuid(), nullable=True),
        sa.Column("recovery_previous_status", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "(status = 'BLOCKED_BY_RECOVERY' AND recovery_epoch IS NOT NULL AND "
                "recovery_previous_status IS NOT NULL AND recovery_previous_status IN "
                "('QUEUED','RUNNING','RETRY_WAIT') AND (recovery_previous_status <> 'RUNNING'"
                " OR target_source_version IS NOT NULL)) OR (status <> 'BLOCKED_BY_RECOVERY' "
                "AND recovery_previous_status IS NULL)"
            ),
            name="learning_replay_jobs_recovery",
        ),
        sa.CheckConstraint(
            (
                "(status = 'RUNNING' AND execution_token IS NOT NULL AND lease_expires_at IS "
                "NOT NULL AND target_source_version IS NOT NULL) OR (status <> 'RUNNING' AND "
                "execution_token IS NULL AND lease_expires_at IS NULL)"
            ),
            name="learning_replay_jobs_lease",
        ),
        sa.CheckConstraint(
            "status <> 'SUCCEEDED' OR target_source_version IS NOT NULL",
            name="learning_replay_jobs_success",
        ),
        sa.CheckConstraint(
            (
                "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_RECOVERY','SUCCEEDED'"
                ",'FAILED','CANCELLED')"
            ),
            name="learning_replay_jobs_status",
        ),
        sa.CheckConstraint(
            "target_source_version IS NULL OR target_source_version >= 0",
            name="learning_replay_jobs_target",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "learning_replay_jobs_active",
        "learning_replay_jobs",
        [sa.literal_column("(true)")],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_RECOVERY')"
        ),
    )


def downgrade() -> None:
    op.drop_index("learning_replay_jobs_active", table_name="learning_replay_jobs")
    op.drop_table("learning_replay_jobs")
