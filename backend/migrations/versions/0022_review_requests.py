"""검토 이슈와 수정안 이력, 사용자 결정 및 적용 대기 요청을 보존합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0022_review_requests"
down_revision = "0021_llm_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_issues",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("issue_id", sa.Text(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.UniqueConstraint("vault_id", "issue_id", name="review_issue_identity"),
        sa.ForeignKeyConstraint(
            ["scope_key", "vault_id"], ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"]
        ),
        sa.CheckConstraint("version > 0 AND revision > 0", name="review_issue_versions"),
        sa.CheckConstraint(
            "status IN ('OPEN','DEFERRED','DISPUTED','APPROVED')", name="review_issue_status"
        ),
    )
    op.create_table(
        "review_proposals",
        sa.Column("issue_id", sa.Uuid(), sa.ForeignKey("review_issues.id"), primary_key=True),
        sa.Column("revision", sa.BigInteger(), primary_key=True),
        sa.Column("manifest_id", sa.Text(), unique=True, nullable=False),
        sa.Column("manifest_hash", sa.Text(), nullable=False),
        sa.Column("import_id", sa.Uuid(), sa.ForeignKey("knowledge_imports.id"), nullable=False),
        sa.Column("patch_hash", sa.Text(), nullable=False),
        sa.Column("data", JSONB(), nullable=False),
        sa.Column(
            "imported_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "revision > 0 AND manifest_hash ~ '^[0-9a-f]{64}$' AND patch_hash ~ '^[0-9a-f]{64}$'",
            name="review_proposal_integrity",
        ),
    )
    op.create_table(
        "review_decisions",
        sa.Column("issue_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.BigInteger(), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("request_id", sa.Uuid(), unique=True),
        sa.Column("request_status", sa.Text()),
        sa.Column(
            "decided_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["issue_id", "revision"], ["review_proposals.issue_id", "review_proposals.revision"]
        ),
        sa.UniqueConstraint("issue_id", "revision", "action", name="review_decision_once"),
        sa.CheckConstraint(
            "version > 0 AND ((action = 'APPROVE' AND request_id IS NOT NULL "
            "AND request_status IS NOT NULL AND request_status = 'PENDING_EXECUTION') "
            "OR (action IN ('DEFER','DISPUTE') AND request_id IS NULL AND request_status IS NULL))",
            name="review_request_state",
        ),
        sa.CheckConstraint(
            "(action = 'DISPUTE') = (reason IS NOT NULL)", name="review_decision_reason"
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM review_issues)")):
        raise RuntimeError("Cannot discard review history")
    op.drop_table("review_decisions")
    op.drop_table("review_proposals")
    op.drop_table("review_issues")
