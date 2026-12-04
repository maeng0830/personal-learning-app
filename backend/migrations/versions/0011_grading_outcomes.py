"""불변 채점 결과를 저장합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_grading_outcomes"
down_revision = "0010_grading_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "grading_outcomes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("response_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("max_score", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("feedback", sa.Text(), nullable=False),
        sa.Column("grading_version", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "(grading_version = 'mcq-v1' AND max_score = 1 AND status IN "
                "('GRADED','INVALIDATED')) OR (grading_version = 'subjective-grading-v1' AND "
                "max_score = 3)"
            ),
            name="grading_outcomes_version",
        ),
        sa.CheckConstraint(
            (
                "(status = 'GRADED' AND score IS NOT NULL AND score BETWEEN 0 AND max_score AND "
                "reason IS NULL) OR (status <> 'GRADED' AND score IS NULL AND reason IS NOT NULL)"
            ),
            name="grading_outcomes_score",
        ),
        sa.CheckConstraint(
            (
                "COALESCE(jsonb_typeof(data) = 'object' AND data -> 'schema_version' = "
                "'1'::jsonb AND data -> 'grading_version' = to_jsonb(grading_version) AND data "
                "-> 'status' = to_jsonb(status), false)"
            ),
            name="grading_outcomes_data",
        ),
        sa.CheckConstraint(
            "status IN ('GRADED','UNCERTAIN','FAILED','SKIPPED_BUDGET','INVALIDATED')",
            name="grading_outcomes_status",
        ),
        sa.CheckConstraint(
            "char_length(feedback) BETWEEN 1 AND 8000", name="grading_outcomes_feedback"
        ),
        sa.CheckConstraint(
            "reason IS NULL OR char_length(reason) BETWEEN 1 AND 1000",
            name="grading_outcomes_reason",
        ),
        sa.ForeignKeyConstraint(
            ["response_id"],
            ["responses.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("response_id", name="grading_outcomes_response"),
    )


def downgrade() -> None:
    op.drop_table("grading_outcomes")
