"""날짜별 세션·생성 작업과 최소 복구 상태를 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_quiz_generation"
down_revision = "0006_learning_identities"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "learning_control",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("recovery_epoch", sa.Uuid(), nullable=True),
        sa.Column(
            "recovery_required", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "projection_rebuild_required",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "NOT recovery_required OR (recovery_epoch IS NOT NULL AND projection_rebuild_required)",
            name="learning_control_recovery",
        ),
        sa.CheckConstraint("id = 1", name="learning_control_singleton"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "daily_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'PLANNED'"), nullable=False),
        sa.Column(
            "generation_status", sa.Text(), server_default=sa.text("'PENDING'"), nullable=False
        ),
        sa.Column("planned_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(generation_status IN ('READY','PARTIAL')) = (published_at IS NOT NULL)",
            name="daily_sessions_publication",
        ),
        sa.CheckConstraint(
            "(status IN ('COMPLETED','COMPLETED_WITH_UNGRADED','NO_VALID_ITEMS',"
            "'FAILED','ABANDONED') "
            "AND closed_at IS NOT NULL AND closed_reason IS NOT NULL) OR "
            "(status IN ('PLANNED','READY','IN_PROGRESS','WAITING_FOR_GRADING') "
            "AND closed_at IS NULL AND closed_reason IS NULL)",
            name="daily_sessions_closure",
        ),
        sa.CheckConstraint(
            "deadline_at = ((session_date + 1)::timestamp AT TIME ZONE 'Asia/Seoul')",
            name="daily_sessions_deadline",
        ),
        sa.CheckConstraint(
            "generation_status IN ('PENDING','QUEUED','RUNNING','RETRY_WAIT',"
            "'BLOCKED_BY_BUDGET','BLOCKED_BY_RECOVERY','READY','PARTIAL','EMPTY','FAILED','EXPIRED')",
            name="daily_sessions_generation_status",
        ),
        sa.CheckConstraint(
            "status IN ('PLANNED','READY','IN_PROGRESS','WAITING_FOR_GRADING','COMPLETED',"
            "'COMPLETED_WITH_UNGRADED','NO_VALID_ITEMS','FAILED','ABANDONED')",
            name="daily_sessions_status",
        ),
        sa.CheckConstraint(
            "status NOT IN ('READY','IN_PROGRESS','WAITING_FOR_GRADING','COMPLETED',"
            "'COMPLETED_WITH_UNGRADED') OR published_at IS NOT NULL",
            name="daily_sessions_public_progress",
        ),
        sa.CheckConstraint("planned_count >= 0", name="daily_sessions_count"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_date", name="daily_sessions_date"),
    )
    op.create_table(
        "quiz_generation_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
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
        sa.Column("recovery_approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'BLOCKED_BY_RECOVERY' AND recovery_epoch IS NOT NULL "
            "AND recovery_previous_status IS NOT NULL "
            "AND recovery_previous_status IN ('QUEUED','RUNNING','RETRY_WAIT',"
            "'BLOCKED_BY_BUDGET')) "
            "OR (status <> 'BLOCKED_BY_RECOVERY' AND recovery_previous_status IS NULL)",
            name="quiz_generation_jobs_recovery",
        ),
        sa.CheckConstraint(
            "(status = 'RUNNING' AND execution_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'RUNNING' AND execution_token IS NULL AND lease_expires_at IS NULL)",
            name="quiz_generation_jobs_lease",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(input_snapshot) = 'object' AND input_snapshot ? 'schema_version' "
            "AND input_snapshot -> 'schema_version' = '1'::jsonb",
            name="quiz_generation_jobs_snapshot",
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED','RUNNING','RETRY_WAIT','BLOCKED_BY_BUDGET','BLOCKED_BY_RECOVERY',"
            "'SUCCEEDED','FAILED','CANCELLED','EXPIRED')",
            name="quiz_generation_jobs_status",
        ),
        sa.CheckConstraint(
            "recovery_approved_at IS NULL OR recovery_epoch IS NOT NULL",
            name="quiz_generation_jobs_approval",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["daily_sessions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", name="quiz_generation_jobs_session"),
    )
    op.execute("INSERT INTO learning_control (id) VALUES (1)")


def downgrade() -> None:
    op.drop_table("quiz_generation_jobs")
    op.drop_table("daily_sessions")
    op.drop_table("learning_control")
