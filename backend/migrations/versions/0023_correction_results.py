"""정정 요청 상태를 확장하고 외부 실행 결과와 확인한 FULL을 보존합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0023_correction_results"
down_revision = "0022_review_requests"
branch_labels = None
depends_on = None


def _states(issue_states, request_states):
    op.drop_constraint("review_issue_status", "review_issues", type_="check")
    op.drop_constraint("review_request_state", "review_decisions", type_="check")
    op.create_check_constraint(
        "review_issue_status",
        "review_issues",
        f"status IN ('OPEN','DEFERRED','DISPUTED','APPROVED'{issue_states})",
    )
    op.create_check_constraint(
        "review_request_state",
        "review_decisions",
        "version > 0 AND ((action = 'APPROVE' AND request_id IS NOT NULL "
        "AND request_status IS NOT NULL "
        f"AND request_status IN ('PENDING_EXECUTION'{request_states})) "
        "OR (action IN ('DEFER','DISPUTE') AND request_id IS NULL AND request_status IS NULL))",
    )


def upgrade() -> None:
    _states(
        ",'CONFLICT','RESOLVED'",
        ",'APPLYING','SYNCING','FAILED_CONFLICT','FAILED_RETRYABLE','COMPLETED'",
    )
    op.create_table(
        "correction_results",
        sa.Column(
            "request_id", sa.Uuid(), sa.ForeignKey("review_decisions.request_id"), primary_key=True
        ),
        sa.Column("sequence", sa.BigInteger(), primary_key=True),
        sa.Column("manifest_id", sa.Text(), unique=True, nullable=False),
        sa.Column("manifest_hash", sa.Text(), nullable=False),
        sa.Column("data", JSONB(), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("confirmed_import_id", sa.Uuid(), sa.ForeignKey("knowledge_imports.id")),
        sa.CheckConstraint(
            "sequence > 0 AND manifest_hash ~ '^[0-9a-f]{64}$'", name="correction_result_integrity"
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM correction_results)")):
        raise RuntimeError("Cannot discard correction results")
    _states("", "")
    op.drop_table("correction_results")
