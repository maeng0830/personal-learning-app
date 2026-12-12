"""두 학습 목적의 월 예산 잠금, 예약과 추가 전용 정산 이력을 보존합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0019_llm_budget"
down_revision = "0018_llm_policies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_budget_months",
        sa.Column("month", sa.Date(), primary_key=True),
        sa.CheckConstraint(
            "isfinite(month) AND EXTRACT(DAY FROM month)=1", name="budget_month_start"
        ),
    )
    op.create_table(
        "llm_reservations",
        sa.Column("attempt_id", sa.Uuid(), primary_key=True),
        sa.Column("generation_attempt_id", sa.Uuid(), sa.ForeignKey("generation_attempts.id")),
        sa.Column("grading_attempt_id", sa.Uuid(), sa.ForeignKey("grading_attempts.id")),
        sa.Column("month", sa.Date(), sa.ForeignKey("llm_budget_months.month"), nullable=False),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reserved_usd", sa.Numeric(20, 9), nullable=False),
        sa.Column("call_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("count_hash", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "num_nonnulls(generation_attempt_id, grading_attempt_id)=1 AND "
            "attempt_id=coalesce(generation_attempt_id, grading_attempt_id)",
            name="reservation_attempt",
        ),
        sa.CheckConstraint(
            "isfinite(reserved_at) AND "
            "month=date_trunc('month', reserved_at AT TIME ZONE 'Asia/Seoul')::date",
            name="reservation_month",
        ),
        sa.CheckConstraint("reserved_usd > 0 AND reserved_usd <= 10", name="reservation_amount"),
        sa.CheckConstraint(
            "COALESCE(jsonb_typeof(call_snapshot)='object' AND "
            "call_snapshot #>> '{policy,purpose}' = CASE WHEN generation_attempt_id IS NOT NULL "
            "THEN 'QUIZ_GENERATION' ELSE 'SUBJECTIVE_GRADING' END, false)",
            name="reservation_purpose",
        ),
        sa.CheckConstraint("count_hash ~ '^[0-9a-f]{64}$'", name="reservation_count_hash"),
    )
    op.create_index("llm_reservation_month", "llm_reservations", ["month"])
    op.create_table(
        "llm_cost_events",
        sa.Column(
            "attempt_id", sa.Uuid(), sa.ForeignKey("llm_reservations.attempt_id"), primary_key=True
        ),
        sa.Column("status", sa.Text(), primary_key=True),
        sa.Column("amount_usd", sa.Numeric(20, 9)),
        sa.Column("receipt", postgresql.JSONB(), nullable=False),
        sa.Column("error_code", sa.Text()),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(status='SETTLED' AND amount_usd IS NOT NULL AND amount_usd >= 0 AND "
            "amount_usd <= 10) OR (status IN ('UNCONFIRMED','REVIEW') AND amount_usd IS NULL)",
            name="cost_event_state",
        ),
        sa.CheckConstraint("jsonb_typeof(receipt)='object'", name="cost_event_receipt"),
        sa.CheckConstraint("isfinite(recorded_at)", name="cost_event_time"),
    )
    op.execute("""
        CREATE FUNCTION public.guard_llm_cost_history() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'LLM cost history is immutable' USING ERRCODE='23000';
        END; $$
    """)
    for table in ("llm_reservations", "llm_cost_events"):
        op.execute(
            f"CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION public.guard_llm_cost_history()"
        )


def downgrade() -> None:
    op.drop_table("llm_cost_events")
    op.drop_table("llm_reservations")
    op.drop_table("llm_budget_months")
    op.execute("DROP FUNCTION public.guard_llm_cost_history()")
