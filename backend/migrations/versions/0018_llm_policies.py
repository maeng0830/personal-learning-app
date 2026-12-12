"""목적별 현재 LLM 설정을 빈 상태로 추가합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0018_llm_policies"
down_revision = "0017_recovery_replay_heads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_policies",
        sa.Column("purpose", sa.Text(), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('QUIZ_GENERATION','SUBJECTIVE_GRADING')", name="llm_policies_purpose"
        ),
        sa.CheckConstraint("provider = 'OPENAI'", name="llm_policies_provider"),
        sa.CheckConstraint("length(model) BETWEEN 1 AND 128", name="llm_policies_model"),
        sa.CheckConstraint("max_output_tokens BETWEEN 16 AND 128000", name="llm_policies_output"),
        sa.CheckConstraint("timeout_seconds > 0", name="llm_policies_timeout"),
        sa.CheckConstraint("version > 0", name="llm_policies_version"),
    )


def downgrade() -> None:
    op.drop_table("llm_policies")
