"""학습 이벤트와 원본/게시 version을 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_learning_events"
down_revision = "0011_grading_outcomes"
branch_labels = None
depends_on = None


def upgrade() -> None:

    op.add_column(
        "learning_control",
        sa.Column("source_version", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "learning_control",
        sa.Column(
            "published_source_version", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.create_check_constraint(
        "learning_control_versions",
        "learning_control",
        "source_version >= published_source_version AND published_source_version >= 0",
    )
    op.create_table(
        "learning_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("response_id", sa.Uuid(), nullable=False),
        sa.Column("outcome_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("receipt_seq", sa.BigInteger(), nullable=False),
        sa.Column("unit_id", sa.Uuid(), nullable=False),
        sa.Column("recipe_id", sa.Uuid(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "COALESCE((event_type = 'GRADED' AND data -> 'invalidation' = 'null'::jsonb) "
                "OR (event_type = 'EXCLUDED' AND jsonb_typeof(data -> 'invalidation') = "
                "'object' AND jsonb_typeof(data -> 'invalidation' -> 'at') = 'string' AND "
                "jsonb_typeof(data -> 'invalidation' -> 'reason') = 'string' AND "
                "char_length(data -> 'invalidation' ->> 'reason') > 0), false)"
            ),
            name="learning_events_invalidation",
        ),
        sa.CheckConstraint(
            (
                "COALESCE(data -> 'observation' -> 'max_score' IN ('1'::jsonb,'3'::jsonb) AND"
                " (data -> 'observation' -> 'score' IN "
                "('0'::jsonb,'1'::jsonb,'2'::jsonb,'3'::jsonb) OR (event_type = 'EXCLUDED' "
                "AND data -> 'observation' -> 'score' = 'null'::jsonb)) AND (data -> "
                "'observation' -> 'max_score' = '3'::jsonb OR data -> 'observation' -> "
                "'score' IN ('0'::jsonb,'1'::jsonb,'null'::jsonb)), false)"
            ),
            name="learning_events_score",
        ),
        sa.CheckConstraint(
            (
                "COALESCE(jsonb_typeof(data) = 'object' AND data -> 'schema_version' = "
                "'1'::jsonb AND data -> 'event_type' = to_jsonb(event_type) AND "
                "jsonb_typeof(data -> 'observation') = 'object' AND data -> 'observation' -> "
                "'response_id' = to_jsonb(response_id::text) AND data -> 'observation' -> "
                "'receipt_seq' = to_jsonb(receipt_seq) AND data -> 'observation' -> 'valid' ="
                " to_jsonb(event_type = 'GRADED'), false)"
            ),
            name="learning_events_snapshot",
        ),
        sa.CheckConstraint("event_type IN ('GRADED','EXCLUDED')", name="learning_events_type"),
        sa.CheckConstraint(
            "source_version > 0 AND receipt_seq > 0", name="learning_events_positive"
        ),
        sa.ForeignKeyConstraint(
            ["outcome_id"],
            ["grading_outcomes.id"],
        ),
        sa.ForeignKeyConstraint(
            ["recipe_id"],
            ["generation_recipes.id"],
        ),
        sa.ForeignKeyConstraint(
            ["response_id"],
            ["responses.id"],
        ),
        sa.ForeignKeyConstraint(
            ["unit_id"],
            ["learning_units.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("response_id", "event_type", name="learning_events_cause"),
        sa.UniqueConstraint("source_version", name="learning_events_version"),
    )


def downgrade() -> None:
    op.drop_table("learning_events")
    op.drop_constraint("learning_control_versions", "learning_control", type_="check")
    op.drop_column("learning_control", "published_source_version")
    op.drop_column("learning_control", "source_version")
