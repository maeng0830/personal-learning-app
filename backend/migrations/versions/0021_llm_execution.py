"""고정한 OpenAI 채점 정책과 논리 요청별 토큰 계산 전송 기록을 보존합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0021_llm_execution"
down_revision = "0020_llm_reconciliation"
branch_labels = None
depends_on = None


def _grading_snapshot(backend):
    op.drop_constraint("grading_jobs_snapshot", "grading_jobs", type_="check")
    op.create_check_constraint(
        "grading_jobs_snapshot",
        "grading_jobs",
        "COALESCE(jsonb_typeof(input_snapshot) = 'object' "
        "AND input_snapshot -> 'schema_version' = '1'::jsonb "
        f"AND ({backend}) "
        "AND input_snapshot -> 'request' -> 'schema_version' = '1'::jsonb "
        "AND input_snapshot -> 'request' -> 'purpose' = '\"SUBJECTIVE_GRADING\"'::jsonb "
        "AND input_snapshot -> 'request' -> 'response_id' = to_jsonb(response_id::text), false)",
    )


def upgrade() -> None:
    _grading_snapshot(
        "input_snapshot ->> 'execution_backend' IN ('SCRIPTED','UNCONFIGURED') "
        "OR (input_snapshot ->> 'execution_backend' = 'OPENAI' "
        "AND jsonb_typeof(input_snapshot -> 'execution') = 'object')"
    )
    op.create_table(
        "llm_input_counts",
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column("body_hash", sa.Text(), nullable=False),
        sa.Column("tokens", sa.Integer()),
        sa.CheckConstraint("body_hash ~ '^[0-9a-f]{64}$'", name="llm_count_hash"),
        sa.CheckConstraint("tokens BETWEEN 1 AND 272000", name="llm_count_range"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM llm_input_counts) OR EXISTS "
            "(SELECT FROM quiz_generation_jobs WHERE "
            "input_snapshot ->> 'execution_backend' = 'OPENAI')"
        )
    ):
        raise RuntimeError("Cannot discard OpenAI requests")
    _grading_snapshot("input_snapshot -> 'execution_backend' = '\"SCRIPTED\"'::jsonb")
    op.drop_table("llm_input_counts")
