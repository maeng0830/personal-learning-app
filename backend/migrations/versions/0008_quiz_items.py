"""고정 퀴즈 슬롯·검증 문항·전체 Claim 근거를 저장합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008_quiz_items"
down_revision = "0007_quiz_generation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quiz_slots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("generation_job_id", sa.Uuid(), nullable=False),
        sa.Column("slot_no", sa.Integer(), nullable=False),
        sa.Column("unit_id", sa.Uuid(), nullable=False),
        sa.Column("recipe_id", sa.Uuid(), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "jsonb_typeof(input_snapshot) = 'object' AND input_snapshot ? 'slot_no' AND "
                "input_snapshot -> 'slot_no' = to_jsonb(slot_no)"
            ),
            name="quiz_slots_snapshot",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','GENERATING','VALIDATED','EXCLUDED')", name="quiz_slots_status"
        ),
        sa.CheckConstraint("slot_no > 0", name="quiz_slots_positive_number"),
        sa.ForeignKeyConstraint(
            ["generation_job_id"],
            ["quiz_generation_jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["recipe_id"],
            ["generation_recipes.id"],
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"],
            ["learning_units.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("generation_job_id", "slot_no", name="quiz_slots_number"),
        sa.UniqueConstraint("generation_job_id", "unit_id", name="quiz_slots_unit"),
    )
    op.create_table(
        "quiz_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("slot_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("format", sa.Text(), nullable=False),
        sa.Column("estimated_b", sa.Float(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("parameters_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidation_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("format IN ('MCQ','SUBJECTIVE')", name="quiz_items_format"),
        sa.CheckConstraint(
            "jsonb_typeof(data) = 'object' AND data ? 'format' "
            "AND data -> 'format' = to_jsonb(format)",
            name="quiz_items_data",
        ),
        sa.CheckConstraint(
            (
                "jsonb_typeof(parameters_snapshot) = 'object' AND parameters_snapshot ? "
                "'algorithm_version' AND parameters_snapshot -> 'algorithm_version' = "
                "to_jsonb('simple-learning-v1'::text)"
            ),
            name="quiz_items_parameters",
        ),
        sa.CheckConstraint(
            (
                "(invalidated_at IS NULL AND invalidation_reason IS NULL) OR "
                "(invalidated_at IS NOT NULL AND invalidation_reason IS NOT NULL)"
            ),
            name="quiz_items_invalidation",
        ),
        sa.CheckConstraint("estimated_b BETWEEN -3 AND 3", name="quiz_items_difficulty"),
        sa.CheckConstraint("version = 1", name="quiz_items_version"),
        sa.ForeignKeyConstraint(
            ["slot_id"],
            ["quiz_slots.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slot_id", name="quiz_items_slot"),
    )
    op.create_table(
        "quiz_item_claims",
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("verification_revision", sa.BigInteger(), nullable=False),
        sa.Column("claim_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="quiz_item_claims_hash"),
        sa.CheckConstraint(
            (
                "jsonb_typeof(claim_snapshot) = 'object' AND claim_snapshot ? 'claim_id' AND "
                "claim_snapshot -> 'claim_id' = to_jsonb(claim_id)"
            ),
            name="quiz_item_claims_snapshot",
        ),
        sa.CheckConstraint("verification_revision > 0", name="quiz_item_claims_revision"),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
            name="quiz_item_claims_version",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["quiz_items.id"],
        ),
        sa.PrimaryKeyConstraint("item_id", "vault_id", "claim_id"),
    )


def downgrade() -> None:
    op.drop_table("quiz_item_claims")
    op.drop_table("quiz_items")
    op.drop_table("quiz_slots")
