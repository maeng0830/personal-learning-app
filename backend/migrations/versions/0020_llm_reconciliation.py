"""복구별 증빙과 시도별 정산, 월별 확인 금액을 추가 전용으로 보존합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0020_llm_reconciliation"
down_revision = "0019_llm_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 기존 REVIEW는 첫 번째 이상으로 유지하고 일반 상태는 종전처럼 한 건만 허용합니다.
    op.add_column(
        "llm_cost_events", sa.Column("occurrence", sa.Integer(), nullable=False, server_default="1")
    )
    op.drop_constraint("llm_cost_events_pkey", "llm_cost_events", type_="primary")
    op.create_primary_key(
        "llm_cost_events_pkey", "llm_cost_events", ["attempt_id", "status", "occurrence"]
    )
    op.create_check_constraint(
        "cost_event_occurrence",
        "llm_cost_events",
        "occurrence >= 1 AND (status='REVIEW' OR occurrence=1)",
    )
    op.create_table(
        "llm_restore_windows",
        sa.Column("recovery_epoch", sa.Uuid(), primary_key=True),
        sa.Column("start_month", sa.Date(), primary_key=True),
        sa.CheckConstraint(
            "isfinite(start_month) AND EXTRACT(DAY FROM start_month)=1", name="restore_window_month"
        ),
    )
    op.create_table(
        "llm_reconciliations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("recovery_epoch", sa.Uuid(), unique=True),
        sa.Column("backup_month", sa.Date()),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("evidence_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("source IN ('PROJECT','KEY')", name="reconciliation_source"),
        sa.CheckConstraint("evidence_hash ~ '^[0-9a-f]{64}$'", name="reconciliation_evidence"),
        sa.CheckConstraint("operator ~ '^[A-Za-z0-9_.-]{1,64}$'", name="reconciliation_operator"),
        sa.CheckConstraint("isfinite(confirmed_at)", name="reconciliation_time"),
        sa.CheckConstraint(
            "(recovery_epoch IS NULL) = (backup_month IS NULL) AND "
            "isfinite(backup_month) AND EXTRACT(DAY FROM backup_month)=1",
            name="reconciliation_backup",
        ),
    )
    op.create_table(
        "llm_attempt_checks",
        sa.Column(
            "attempt_id", sa.Uuid(), sa.ForeignKey("llm_reservations.attempt_id"), primary_key=True
        ),
        sa.Column("review_no", sa.Integer(), primary_key=True),
        sa.CheckConstraint("review_no >= 0", name="attempt_check_review"),
        sa.Column(
            "reconciliation_id", sa.Uuid(), sa.ForeignKey("llm_reconciliations.id"), nullable=False
        ),
        sa.Column("previous_usd", sa.Numeric(20, 9), nullable=False),
        sa.Column("amount_usd", sa.Numeric(20, 9), nullable=False),
        sa.CheckConstraint(
            "previous_usd >= 0 AND previous_usd < 'Infinity' AND "
            "amount_usd >= 0 AND amount_usd < 'Infinity'",
            name="attempt_check_amounts",
        ),
    )
    op.create_table(
        "llm_month_checks",
        sa.Column(
            "reconciliation_id",
            sa.Uuid(),
            sa.ForeignKey("llm_reconciliations.id"),
            primary_key=True,
        ),
        sa.Column("month", sa.Date(), sa.ForeignKey("llm_budget_months.month"), primary_key=True),
        sa.Column("known_usd", sa.Numeric(20, 9), nullable=False),
        sa.Column("verified_usd", sa.Numeric(20, 9), nullable=False),
        sa.CheckConstraint(
            "known_usd >= 0 AND verified_usd >= known_usd AND verified_usd < 'Infinity'",
            name="month_check_amounts",
        ),
    )
    op.create_index("llm_month_check_month", "llm_month_checks", ["month"])
    for table in (
        "llm_restore_windows",
        "llm_reconciliations",
        "llm_attempt_checks",
        "llm_month_checks",
    ):
        op.execute(
            f"CREATE TRIGGER {table}_guard BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION public.guard_llm_cost_history()"
        )


def downgrade() -> None:
    # 이전 스키마로 표현할 수 없는 승인 이력이나 복원 기간을 지우지 않습니다.
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM llm_restore_windows) "
            "OR EXISTS (SELECT FROM llm_reconciliations) "
            "OR EXISTS (SELECT FROM llm_cost_events WHERE occurrence > 1)"
        )
    ):
        raise RuntimeError("Cannot discard LLM reconciliation history")
    op.drop_constraint("llm_cost_events_pkey", "llm_cost_events", type_="primary")
    op.create_primary_key("llm_cost_events_pkey", "llm_cost_events", ["attempt_id", "status"])
    op.drop_column("llm_cost_events", "occurrence")
    op.drop_table("llm_restore_windows")
    op.drop_table("llm_month_checks")
    op.drop_table("llm_attempt_checks")
    op.drop_table("llm_reconciliations")
