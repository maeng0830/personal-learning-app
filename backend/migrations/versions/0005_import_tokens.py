"""import 전용 토큰 digest와 고정된 scope 권한을 추가합니다."""

import sqlalchemy as sa
from alembic import op

revision = "0005_import_tokens"
down_revision = "0004_knowledge_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_import_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("octet_length(token_hash) = 32", name="knowledge_import_tokens_hash"),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at", name="knowledge_import_tokens_time"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_table(
        "knowledge_import_token_scopes",
        sa.Column("token_id", sa.Uuid(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["token_id"], ["knowledge_import_tokens.id"]),
        sa.ForeignKeyConstraint(["scope_key"], ["knowledge_scopes.scope_key"]),
        sa.PrimaryKeyConstraint("token_id", "scope_key"),
    )


def downgrade() -> None:
    op.drop_table("knowledge_import_token_scopes")
    op.drop_table("knowledge_import_tokens")
