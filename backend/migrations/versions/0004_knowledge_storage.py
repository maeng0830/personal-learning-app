"""지식 스냅샷 이력과 원자적 동기화 상태를 추가합니다."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_knowledge_storage"
down_revision = "0003_login_limits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_vaults",
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("vault_id"),
    )
    op.create_table(
        "knowledge_scopes",
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.Column("relative_dir", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "configuration_version", sa.BigInteger(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("current_import_id", sa.Uuid(), nullable=True),
        sa.Column("sync_state", sa.Text(), server_default=sa.text("'EMPTY'"), nullable=False),
        sa.Column(
            "requires_new_revision", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_manifest_id", sa.Text(), nullable=True),
        sa.Column("lease_previous_state", sa.Text(), nullable=True),
        sa.Column("lease_previous_requires_new_revision", sa.Boolean(), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(sync_state <> 'SYNCING' AND lease_token IS NULL AND lease_expires_at IS NULL "
            "AND lease_manifest_id IS NULL AND lease_previous_state IS NULL "
            "AND lease_previous_requires_new_revision IS NULL) OR "
            "(lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_manifest_id IS NOT NULL AND lease_previous_state IS NOT NULL "
            "AND lease_previous_requires_new_revision IS NOT NULL AND sync_state='SYNCING')",
            name="knowledge_scopes_lease",
        ),
        sa.CheckConstraint(
            "sync_state <> 'READY' OR current_import_id IS NOT NULL", name="knowledge_scopes_ready"
        ),
        sa.CheckConstraint(
            "sync_state IN ('EMPTY','SYNCING','READY','BLOCKED')", name="knowledge_scopes_state"
        ),
        sa.CheckConstraint("configuration_version > 0", name="knowledge_scopes_version"),
        sa.ForeignKeyConstraint(
            ["vault_id"],
            ["knowledge_vaults.vault_id"],
        ),
        sa.PrimaryKeyConstraint("scope_key"),
        sa.UniqueConstraint("scope_key", "vault_id", name="knowledge_scopes_key_vault"),
        sa.UniqueConstraint("vault_id", "scope_id", name="knowledge_scopes_identity"),
    )
    op.create_table(
        "knowledge_source_snapshots",
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("source_snapshot_id", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(
            ["vault_id"],
            ["knowledge_vaults.vault_id"],
        ),
        sa.PrimaryKeyConstraint("vault_id", "source_snapshot_id"),
    )
    op.create_table(
        "knowledge_claims",
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("owner_scope_key", sa.Text(), nullable=True),
        sa.Column("current_import_id", sa.Uuid(), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(
            "NOT active OR (owner_scope_key IS NOT NULL AND current_import_id IS NOT NULL)",
            name="knowledge_claims_active",
        ),
        sa.ForeignKeyConstraint(
            ["owner_scope_key", "vault_id"],
            ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id"],
            ["knowledge_vaults.vault_id"],
        ),
        sa.PrimaryKeyConstraint("vault_id", "claim_id"),
    )
    op.create_table(
        "knowledge_concepts",
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("concept_id", sa.Text(), nullable=False),
        sa.Column("owner_scope_key", sa.Text(), nullable=True),
        sa.Column("current_import_id", sa.Uuid(), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint(
            "NOT active OR (owner_scope_key IS NOT NULL AND current_import_id IS NOT NULL)",
            name="knowledge_concepts_active",
        ),
        sa.ForeignKeyConstraint(
            ["owner_scope_key", "vault_id"],
            ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id"],
            ["knowledge_vaults.vault_id"],
        ),
        sa.PrimaryKeyConstraint("vault_id", "concept_id"),
    )
    op.create_table(
        "knowledge_imports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("manifest_id", sa.Text(), nullable=False),
        sa.Column("scope_key", sa.Text(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("export_revision", sa.BigInteger(), nullable=False),
        sa.Column("manifest_sha256", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("adapter_version", sa.Text(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "applied_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("changes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("manifest_sha256 ~ '^[0-9a-f]{64}$'", name="knowledge_imports_hash"),
        sa.CheckConstraint("export_revision > 0", name="knowledge_imports_positive_revision"),
        sa.CheckConstraint("size_bytes BETWEEN 1 AND 8388608", name="knowledge_imports_size"),
        sa.ForeignKeyConstraint(
            ["scope_key", "vault_id"],
            ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "vault_id", name="knowledge_imports_id_vault"),
        sa.UniqueConstraint("manifest_id"),
        sa.UniqueConstraint("scope_key", "export_revision", name="knowledge_imports_revision"),
        sa.UniqueConstraint("scope_key", "id", name="knowledge_imports_scope_id"),
    )
    op.create_table(
        "knowledge_concept_versions",
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("concept_id", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id"],
            ["knowledge_imports.id", "knowledge_imports.vault_id"],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id", "concept_id"],
            ["knowledge_concepts.vault_id", "knowledge_concepts.concept_id"],
        ),
        sa.PrimaryKeyConstraint("import_id", "vault_id", "concept_id"),
    )
    op.create_table(
        "knowledge_import_sources",
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("source_snapshot_id", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id"],
            ["knowledge_imports.id", "knowledge_imports.vault_id"],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id", "source_snapshot_id"],
            [
                "knowledge_source_snapshots.vault_id",
                "knowledge_source_snapshots.source_snapshot_id",
            ],
        ),
        sa.PrimaryKeyConstraint("import_id", "vault_id", "source_snapshot_id"),
    )
    op.create_table(
        "knowledge_verifications",
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("record_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="knowledge_verifications_hash"),
        sa.CheckConstraint(
            "status IN ('UNVERIFIED','VERIFIED','CONTRADICTED','NEEDS_REVIEW','OUTDATED')",
            name="knowledge_verifications_status",
        ),
        sa.CheckConstraint(
            "(revision=0 AND record_id IS NULL) OR (revision>0 AND record_id IS NOT NULL)",
            name="knowledge_verifications_record_revision",
        ),
        sa.CheckConstraint("revision >= 0", name="knowledge_verifications_revision"),
        sa.ForeignKeyConstraint(
            ["vault_id", "claim_id"],
            ["knowledge_claims.vault_id", "knowledge_claims.claim_id"],
        ),
        sa.PrimaryKeyConstraint("vault_id", "claim_id", "revision"),
        sa.UniqueConstraint("vault_id", "record_id", name="knowledge_verifications_record"),
    )
    op.create_table(
        "knowledge_claim_versions",
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("concept_id", sa.Text(), nullable=False),
        sa.Column("verification_revision", sa.BigInteger(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="knowledge_claim_versions_hash"),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id", "concept_id"],
            [
                "knowledge_concept_versions.import_id",
                "knowledge_concept_versions.vault_id",
                "knowledge_concept_versions.concept_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id"],
            ["knowledge_imports.id", "knowledge_imports.vault_id"],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id", "claim_id", "verification_revision"],
            [
                "knowledge_verifications.vault_id",
                "knowledge_verifications.claim_id",
                "knowledge_verifications.revision",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["vault_id", "claim_id"],
            ["knowledge_claims.vault_id", "knowledge_claims.claim_id"],
        ),
        sa.PrimaryKeyConstraint("import_id", "vault_id", "claim_id"),
    )
    op.create_table(
        "knowledge_blocks",
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("issue_id", sa.Text(), nullable=False),
        sa.Column("first_seen_import_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["first_seen_import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
        ),
        sa.PrimaryKeyConstraint("vault_id", "claim_id", "issue_id"),
    )
    op.create_table(
        "knowledge_claim_sources",
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("vault_id", sa.Text(), nullable=False),
        sa.Column("claim_id", sa.Text(), nullable=False),
        sa.Column("source_snapshot_id", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["import_id", "vault_id", "source_snapshot_id"],
            [
                "knowledge_import_sources.import_id",
                "knowledge_import_sources.vault_id",
                "knowledge_import_sources.source_snapshot_id",
            ],
        ),
        sa.PrimaryKeyConstraint("import_id", "vault_id", "claim_id", "source_snapshot_id"),
    )
    op.create_foreign_key(
        "knowledge_claims_current",
        "knowledge_claims",
        "knowledge_claim_versions",
        ["current_import_id", "vault_id", "claim_id"],
        ["import_id", "vault_id", "claim_id"],
        use_alter=True,
    )
    op.create_foreign_key(
        "knowledge_concepts_current",
        "knowledge_concepts",
        "knowledge_concept_versions",
        ["current_import_id", "vault_id", "concept_id"],
        ["import_id", "vault_id", "concept_id"],
        use_alter=True,
    )
    op.create_foreign_key(
        "knowledge_scopes_head",
        "knowledge_scopes",
        "knowledge_imports",
        ["scope_key", "current_import_id"],
        ["scope_key", "id"],
        use_alter=True,
    )
    op.create_index(
        op.f("ix_knowledge_claims_owner_scope_key"),
        "knowledge_claims",
        ["owner_scope_key"],
        unique=False,
    )
    op.create_index(
        op.f("ix_knowledge_concepts_owner_scope_key"),
        "knowledge_concepts",
        ["owner_scope_key"],
        unique=False,
    )

    op.execute("""
        CREATE FUNCTION public.reject_knowledge_history_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Knowledge history is immutable' USING ERRCODE = '23000';
        END;
        $$
    """)
    for table in (
        "knowledge_imports",
        "knowledge_concept_versions",
        "knowledge_claim_versions",
        "knowledge_source_snapshots",
        "knowledge_import_sources",
        "knowledge_verifications",
        "knowledge_claim_sources",
    ):
        op.execute(
            "CREATE TRIGGER knowledge_history_immutable BEFORE UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW "
            "EXECUTE FUNCTION public.reject_knowledge_history_change()"
        )


def downgrade() -> None:
    op.drop_constraint("knowledge_claims_current", "knowledge_claims", type_="foreignkey")
    op.drop_constraint("knowledge_concepts_current", "knowledge_concepts", type_="foreignkey")
    op.drop_constraint("knowledge_scopes_head", "knowledge_scopes", type_="foreignkey")
    op.drop_table("knowledge_claim_sources")
    op.drop_table("knowledge_blocks")
    op.drop_table("knowledge_claim_versions")
    op.drop_table("knowledge_verifications")
    op.drop_table("knowledge_import_sources")
    op.drop_table("knowledge_concept_versions")
    op.drop_table("knowledge_imports")
    op.drop_table("knowledge_concepts")
    op.drop_table("knowledge_claims")
    op.drop_table("knowledge_source_snapshots")
    op.drop_table("knowledge_scopes")
    op.drop_table("knowledge_vaults")
    op.execute("DROP FUNCTION public.reject_knowledge_history_change()")
