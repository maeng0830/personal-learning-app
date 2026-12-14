"""서버 키별로 마지막으로 확인한 OpenAI 모델 목록을 보관합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0025_model_catalog"
down_revision = "0024_correction_study"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_model_catalogs",
        sa.Column("key_digest", sa.Text(), primary_key=True),
        sa.Column("models", JSONB(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.CheckConstraint("key_digest ~ '^[0-9a-f]{64}$'", name="catalog_digest"),
        sa.CheckConstraint("jsonb_typeof(models) = 'object'", name="catalog_models"),
    )


def downgrade() -> None:
    op.drop_table("llm_model_catalogs")
