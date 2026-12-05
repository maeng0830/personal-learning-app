"""학습 단위와 Recipe의 재생성 가능한 계산 결과를 추가합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0014_learning_projection"
down_revision = "0013_learning_replay"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "learning_unit_states",
        sa.Column("unit_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.BigInteger(), nullable=False),
        sa.Column("algorithm_version", sa.Text(), nullable=False),
        sa.Column("theta", sa.Float(), nullable=False),
        sa.Column("uncertainty", sa.Float(), nullable=False),
        sa.Column("effective_answer_count", sa.BigInteger(), nullable=False),
        sa.Column("correct_count", sa.BigInteger(), nullable=False),
        sa.Column("partial_count", sa.BigInteger(), nullable=False),
        sa.Column("incorrect_count", sa.BigInteger(), nullable=False),
        sa.Column("interval_days", sa.Integer(), nullable=False),
        sa.Column("next_review_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_answer_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("high_confidence_error_count", sa.Integer(), nullable=False),
        sa.CheckConstraint("source_version >= 0", name="learning_unit_states_version"),
        sa.CheckConstraint(
            "algorithm_version = 'simple-learning-v1'", name="learning_unit_states_algorithm"
        ),
        sa.CheckConstraint("theta BETWEEN -3 AND 3", name="learning_unit_states_theta"),
        sa.CheckConstraint("uncertainty BETWEEN 0 AND 1", name="learning_unit_states_uncertainty"),
        sa.CheckConstraint(
            "effective_answer_count > 0 AND correct_count >= 0 AND partial_count >= 0 "
            "AND incorrect_count >= 0 AND "
            "effective_answer_count = correct_count + partial_count + incorrect_count",
            name="learning_unit_states_counts",
        ),
        sa.CheckConstraint(
            "high_confidence_error_count BETWEEN 0 AND LEAST(5, incorrect_count)",
            name="learning_unit_states_risk",
        ),
        sa.CheckConstraint("interval_days BETWEEN 1 AND 30", name="learning_unit_states_interval"),
        sa.CheckConstraint(
            "isfinite(last_answer_at) AND isfinite(next_review_at) AND "
            "EXTRACT(EPOCH FROM (next_review_at - last_answer_at)) = interval_days * 86400",
            name="learning_unit_states_review",
        ),
        sa.ForeignKeyConstraint(["unit_id"], ["learning_units.id"]),
        sa.PrimaryKeyConstraint("unit_id"),
    )
    op.create_table(
        "recipe_states",
        sa.Column("recipe_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.BigInteger(), nullable=False),
        sa.Column("algorithm_version", sa.Text(), nullable=False),
        sa.Column("calibration_offset", sa.Float(), nullable=False),
        sa.Column("effective_answer_count", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("source_version >= 0", name="recipe_states_version"),
        sa.CheckConstraint(
            "algorithm_version = 'simple-learning-v1'", name="recipe_states_algorithm"
        ),
        sa.CheckConstraint("calibration_offset BETWEEN -1 AND 1", name="recipe_states_offset"),
        sa.CheckConstraint("effective_answer_count > 0", name="recipe_states_count"),
        sa.ForeignKeyConstraint(["recipe_id"], ["generation_recipes.id"]),
        sa.PrimaryKeyConstraint("recipe_id"),
    )


def downgrade() -> None:
    op.drop_table("recipe_states")
    op.drop_table("learning_unit_states")
