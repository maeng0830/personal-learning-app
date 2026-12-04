"""주관식 채점 작업과 복원 보류 필드를 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_grading_jobs"
down_revision = "0009_quiz_responses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "grading_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("response_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'QUEUED'"), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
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
                "('QUEUED','RUNNING','RETRY_WAIT')) OR (status <> 'BLOCKED_BY_RECOVERY' AND "
                "recovery_previous_status IS NULL)"
            ),
            name="grading_jobs_recovery",
        ),
        sa.CheckConstraint(
            (
                "(status = 'RUNNING' AND execution_token IS NOT NULL AND lease_expires_at IS NOT "
                "NULL) OR (status <> 'RUNNING' AND execution_token IS NULL AND lease_expires_at "
                "IS NULL)"
            ),
            name="grading_jobs_lease",
        ),
        sa.CheckConstraint(
            (
                "status IN "
                "('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_RECOVERY','SUCCEEDED','FAILED','CANCELLED')"
            ),
            name="grading_jobs_status",
        ),
        sa.CheckConstraint(
            (
                "COALESCE(jsonb_typeof(input_snapshot) = 'object' AND input_snapshot -> "
                "'schema_version' = '1'::jsonb AND input_snapshot -> 'execution_backend' = "
                "'\"SCRIPTED\"'::jsonb AND input_snapshot -> 'request' -> 'schema_version' = "
                "'1'::jsonb AND input_snapshot -> 'request' -> 'purpose' = "
                "'\"SUBJECTIVE_GRADING\"'::jsonb AND input_snapshot -> 'request' -> 'response_id' "
                "= to_jsonb(response_id::text), false)"
            ),
            name="grading_jobs_snapshot",
        ),
        sa.ForeignKeyConstraint(
            ["response_id"],
            ["responses.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("response_id", name="grading_jobs_response"),
    )


def downgrade() -> None:
    op.drop_table("grading_jobs")
