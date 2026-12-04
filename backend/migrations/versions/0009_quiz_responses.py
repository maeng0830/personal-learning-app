"""답변 원본과 전역 접수 순번을 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009_quiz_responses"
down_revision = "0008_quiz_items"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "learning_control",
        sa.Column("next_receipt_seq", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
    )
    op.create_check_constraint(
        "learning_control_receipt", "learning_control", "next_receipt_seq > 0"
    )
    op.create_table(
        "responses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("submission_key", sa.Uuid(), nullable=False),
        sa.Column("question_version", sa.Integer(), nullable=False),
        sa.Column("confidence", sa.Integer(), nullable=False),
        sa.Column("receipt_seq", sa.BigInteger(), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answer", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "jsonb_typeof(input_snapshot) = 'object' AND input_snapshot ? 'schema_version' "
            "AND input_snapshot -> 'schema_version' = '1'::jsonb",
            name="responses_snapshot",
        ),
        sa.CheckConstraint(
            "COALESCE(jsonb_typeof(answer) = 'object' AND ((answer -> 'format' = '\"MCQ\"'::jsonb "
            "AND answer ? 'choice_id' AND jsonb_typeof(answer -> 'choice_id') = 'string') OR "
            "(answer -> 'format' = '\"SUBJECTIVE\"'::jsonb AND answer ? 'text' "
            "AND jsonb_typeof(answer -> 'text') = 'string')) AND answer ? 'format', false)",
            name="responses_answer",
        ),
        sa.CheckConstraint("confidence BETWEEN 1 AND 4", name="responses_confidence"),
        sa.CheckConstraint("question_version = 1", name="responses_version"),
        sa.CheckConstraint("receipt_seq > 0", name="responses_positive_receipt"),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["quiz_items.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("item_id", name="responses_item"),
        sa.UniqueConstraint("receipt_seq", name="responses_receipt"),
        sa.UniqueConstraint("submission_key", name="responses_submission"),
    )


def downgrade() -> None:
    op.drop_table("responses")
    op.drop_constraint("learning_control_receipt", "learning_control", type_="check")
    op.drop_column("learning_control", "next_receipt_seq")
