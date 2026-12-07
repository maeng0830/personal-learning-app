"""주관식 채점의 불변 요청별 호출 시도 원장을 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0016_grading_attempts"
down_revision = "0015_generation_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "grading_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("grading_jobs.id"), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("attempt_no", sa.SmallInteger(), nullable=False),
        sa.Column("execution_token", sa.Uuid(), nullable=False),
        sa.Column("recovery_epoch", sa.Uuid()),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'STARTED'")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("result", postgresql.JSONB(none_as_null=True)),
        sa.Column("error_code", sa.Text()),
        sa.Column("retry_not_before", sa.DateTime(timezone=True)),
        sa.Column("retry_after_seconds", sa.Integer()),
        sa.UniqueConstraint("job_id", "attempt_no", name="grading_attempts_number"),
        sa.CheckConstraint("attempt_no BETWEEN 1 AND 3", name="grading_attempts_limit"),
        sa.CheckConstraint("input_hash ~ '^[0-9a-f]{64}$'", name="grading_attempts_hash"),
        sa.CheckConstraint(
            "(status='STARTED' AND finished_at IS NULL AND result IS NULL AND error_code IS NULL "
            "AND retry_not_before IS NULL AND retry_after_seconds IS NULL) OR "
            "(status='RESPONDED' AND finished_at IS NOT NULL AND result IS NOT NULL "
            "AND error_code IS NULL AND retry_not_before IS NULL "
            "AND retry_after_seconds IS NULL) OR "
            "(status='FAILED' AND finished_at IS NOT NULL AND result IS NULL "
            "AND error_code IS NOT NULL)",
            name="grading_attempts_state",
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN ('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED',"
            "'INVALID_OUTPUT','OUTPUT_TOO_LARGE','NOT_CONFIGURED','PERMANENT_ERROR',"
            "'SCRIPT_EXHAUSTED','UNEXPECTED_REQUEST','BUDGET_UNAVAILABLE')",
            name="grading_attempts_error",
        ),
        sa.CheckConstraint(
            "isfinite(started_at) AND (finished_at IS NULL OR (isfinite(finished_at) "
            "AND finished_at>=started_at)) AND (retry_not_before IS NULL OR "
            "(status='FAILED' AND attempt_no<3 AND error_code IN "
            "('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED') AND isfinite(retry_not_before) "
            "AND retry_not_before>=finished_at))",
            name="grading_attempts_times",
        ),
        sa.CheckConstraint(
            "result IS NULL OR jsonb_typeof(result)='object'", name="grading_attempts_result"
        ),
        sa.CheckConstraint(
            "retry_after_seconds IS NULL OR (status='FAILED' "
            "AND retry_after_seconds BETWEEN 0 AND 2147483647)",
            name="grading_attempts_retry_after",
        ),
    )
    op.execute("""
        CREATE FUNCTION public.guard_grading_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='DELETE' OR OLD.status<>'STARTED' OR
               NEW.status NOT IN ('RESPONDED','FAILED') OR
               ROW(NEW.id,NEW.job_id,NEW.request_id,NEW.input_hash,NEW.attempt_no,
                   NEW.execution_token,NEW.recovery_epoch,NEW.started_at) IS DISTINCT FROM
               ROW(OLD.id,OLD.job_id,OLD.request_id,OLD.input_hash,OLD.attempt_no,
                   OLD.execution_token,OLD.recovery_epoch,OLD.started_at) THEN
                RAISE EXCEPTION 'Grading attempt identity or result is immutable'
                    USING ERRCODE='23000';
            END IF;
            RETURN NEW;
        END; $$
    """)
    op.execute(
        "CREATE TRIGGER grading_attempt_guard BEFORE UPDATE OR DELETE ON grading_attempts "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_grading_attempt()"
    )


def downgrade() -> None:
    op.drop_table("grading_attempts")
    op.execute("DROP FUNCTION public.guard_grading_attempt()")
