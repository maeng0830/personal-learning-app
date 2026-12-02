"""학습 단위와 Recipe의 identity를 추가합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0006_learning_identities"
down_revision = "0005_import_tokens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "learning_units",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("concept_id", sa.Text(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["vault_id", "concept_id"],
            ["knowledge_concepts.vault_id", "knowledge_concepts.concept_id"],
            name="learning_units_concept",
        ),
        sa.UniqueConstraint("vault_id", "concept_id", "objective", name="learning_units_identity"),
        sa.CheckConstraint(
            "objective IN ('RECALL','UNDERSTAND','COMPARE','APPLY','ANALYZE')",
            name="learning_units_objective",
        ),
    )
    op.create_table(
        "generation_recipes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("prior_version", sa.Text(), nullable=False),
        sa.Column("format", sa.Text(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("reasoning_depth", sa.Integer(), nullable=False),
        sa.Column("context_complexity", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "prior_version",
            "format",
            "objective",
            "reasoning_depth",
            "context_complexity",
            name="generation_recipes_identity",
        ),
        sa.CheckConstraint("prior_version = 'recipe-prior-v1'", name="generation_recipes_prior"),
        sa.CheckConstraint("format IN ('MCQ','SUBJECTIVE')", name="generation_recipes_format"),
        sa.CheckConstraint(
            "objective IN ('RECALL','UNDERSTAND','COMPARE','APPLY','ANALYZE')",
            name="generation_recipes_objective",
        ),
        sa.CheckConstraint("reasoning_depth BETWEEN 1 AND 4", name="generation_recipes_depth"),
        sa.CheckConstraint("context_complexity BETWEEN 1 AND 4", name="generation_recipes_context"),
    )


def downgrade() -> None:
    op.drop_table("generation_recipes")
    op.drop_table("learning_units")
