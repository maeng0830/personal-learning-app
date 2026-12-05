"""생성 논리 요청·슬롯 회차·호출 시도 이력을 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015_generation_requests"
down_revision = "0014_learning_projection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "generation_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.CheckConstraint("input_hash ~ '^[0-9a-f]{64}$'", name="generation_requests_hash"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "COALESCE(jsonb_typeof(input_snapshot) = 'object' AND "
            "input_snapshot -> 'schema_version' = '1'::jsonb AND "
            "input_snapshot -> 'purpose' = to_jsonb('QUIZ_GENERATION'::text) AND "
            "input_snapshot -> 'request_id' = to_jsonb(id::text), false)",
            name="generation_requests_snapshot",
        ),
        sa.ForeignKeyConstraint(["job_id"], ["quiz_generation_jobs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "generation_request_slots",
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("quality_round", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("quality_round BETWEEN 1 AND 3", name="generation_request_slots_limit"),
        sa.ForeignKeyConstraint(["request_id"], ["generation_requests.id"]),
        sa.ForeignKeyConstraint(["slot_id"], ["quiz_slots.id"]),
        sa.PrimaryKeyConstraint("request_id", "slot_id"),
        sa.UniqueConstraint("slot_id", "quality_round", name="generation_request_slots_round"),
    )
    op.create_table(
        "generation_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_no", sa.SmallInteger(), nullable=False),
        sa.Column("execution_token", sa.Uuid(), nullable=False),
        sa.Column("recovery_epoch", sa.Uuid(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'STARTED'"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("retry_not_before", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retry_after_seconds", sa.Integer(), nullable=True),
        sa.CheckConstraint("attempt_no BETWEEN 1 AND 3", name="generation_attempts_limit"),
        sa.CheckConstraint(
            "(status = 'STARTED' AND finished_at IS NULL AND result IS NULL AND "
            "error_code IS NULL AND retry_not_before IS NULL) OR "
            "(status = 'RESPONDED' AND finished_at IS NOT NULL AND result IS NOT NULL AND "
            "error_code IS NULL AND retry_not_before IS NULL) OR "
            "(status = 'FAILED' AND finished_at IS NOT NULL AND result IS NULL AND "
            "error_code IS NOT NULL)",
            name="generation_attempts_state",
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN ('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED',"
            "'NOT_CONFIGURED','PERMANENT_ERROR','SCRIPT_EXHAUSTED','UNEXPECTED_REQUEST')",
            name="generation_attempts_error",
        ),
        sa.CheckConstraint(
            "isfinite(started_at) AND (finished_at IS NULL OR "
            "(isfinite(finished_at) AND finished_at >= started_at)) AND "
            "(retry_not_before IS NULL OR (status = 'FAILED' AND attempt_no < 3 AND "
            "error_code IN ('TIMEOUT','TRANSIENT_ERROR','RATE_LIMITED') AND "
            "isfinite(retry_not_before) AND retry_not_before >= finished_at))",
            name="generation_attempts_times",
        ),
        sa.CheckConstraint(
            "result IS NULL OR jsonb_typeof(result) = 'object'", name="generation_attempts_result"
        ),
        sa.CheckConstraint(
            "retry_after_seconds IS NULL OR (status = 'FAILED' AND "
            "retry_after_seconds BETWEEN 0 AND 2147483647)",
            name="generation_attempts_retry_after",
        ),
        sa.ForeignKeyConstraint(["request_id"], ["generation_requests.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id", "attempt_no", name="generation_attempts_number"),
    )
    op.execute("""
        CREATE FUNCTION public.guard_generation_history() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR TG_TABLE_NAME <> 'generation_attempts' THEN
                RAISE EXCEPTION 'Generation history is immutable' USING ERRCODE = '23000';
            END IF;
            IF OLD.status <> 'STARTED' OR NEW.status NOT IN ('RESPONDED','FAILED') OR
               ROW(NEW.id,NEW.request_id,NEW.attempt_no,NEW.execution_token,
                   NEW.recovery_epoch,NEW.started_at) IS DISTINCT FROM
               ROW(OLD.id,OLD.request_id,OLD.attempt_no,OLD.execution_token,
                   OLD.recovery_epoch,OLD.started_at) THEN
                RAISE EXCEPTION 'Generation attempt identity or result is immutable'
                    USING ERRCODE = '23000';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    for table in ("generation_requests", "generation_request_slots", "generation_attempts"):
        op.execute(
            f"CREATE TRIGGER generation_history_guard BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION public.guard_generation_history()"
        )


def downgrade() -> None:
    for table in ("generation_attempts", "generation_request_slots", "generation_requests"):
        op.drop_table(table)
    op.execute("DROP FUNCTION public.guard_generation_history()")
