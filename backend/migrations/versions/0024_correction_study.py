"""정정 후 Claim별 학습 승인과 현재 차단의 승인 연결을 구분합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0024_correction_study"
down_revision = "0023_correction_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "correction_study_approvals",
        sa.Column("vault_id", sa.Text(), primary_key=True),
        sa.Column("claim_id", sa.Text(), primary_key=True),
        sa.Column("issue_id", sa.Text(), primary_key=True),
        sa.Column("import_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "request_id", sa.Uuid(), sa.ForeignKey("review_decisions.request_id"), nullable=False
        ),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column(
            "approved_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id", "issue_id"], ["review_issues.vault_id", "review_issues.issue_id"]
        ),
        sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="correction_study_hash"),
    )
    op.execute(
        "CREATE TRIGGER knowledge_history_immutable BEFORE UPDATE OR DELETE "
        "ON correction_study_approvals FOR EACH ROW "
        "EXECUTE FUNCTION public.reject_knowledge_history_change()"
    )
    op.add_column("knowledge_blocks", sa.Column("study_import_id", sa.Uuid()))
    op.create_foreign_key(
        "knowledge_block_study",
        "knowledge_blocks",
        "correction_study_approvals",
        ["vault_id", "claim_id", "issue_id", "study_import_id"],
        ["vault_id", "claim_id", "issue_id", "import_id"],
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM correction_study_approvals)")):
        raise RuntimeError("Cannot discard study approvals")
    op.drop_constraint("knowledge_block_study", "knowledge_blocks", type_="foreignkey")
    op.drop_column("knowledge_blocks", "study_import_id")
    op.drop_table("correction_study_approvals")
