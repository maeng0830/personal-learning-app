"""지식 identity·불변 버전·동기화 상태를 같은 ORM metadata에 등록합니다."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from personal_learning_app.auth import Base


class KnowledgeVault(Base):
    __tablename__ = "knowledge_vaults"

    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)


class KnowledgeScope(Base):
    __tablename__ = "knowledge_scopes"
    __table_args__ = (
        UniqueConstraint("vault_id", "scope_id", name="knowledge_scopes_identity"),
        UniqueConstraint("scope_key", "vault_id", name="knowledge_scopes_key_vault"),
        ForeignKeyConstraint(
            ["scope_key", "current_import_id"],
            ["knowledge_imports.scope_key", "knowledge_imports.id"],
            name="knowledge_scopes_head",
            use_alter=True,
        ),
        CheckConstraint("configuration_version > 0", name="knowledge_scopes_version"),
        CheckConstraint(
            "sync_state IN ('EMPTY','SYNCING','READY','BLOCKED')", name="knowledge_scopes_state"
        ),
        CheckConstraint(
            "sync_state <> 'READY' OR current_import_id IS NOT NULL", name="knowledge_scopes_ready"
        ),
        CheckConstraint(
            "(sync_state <> 'SYNCING' AND lease_token IS NULL AND lease_expires_at IS NULL "
            "AND lease_manifest_id IS NULL "
            "AND lease_previous_state IS NULL AND lease_previous_requires_new_revision IS NULL) OR "
            "(lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_manifest_id IS NOT NULL AND lease_previous_state IS NOT NULL "
            "AND lease_previous_requires_new_revision IS NOT NULL AND sync_state='SYNCING')",
            name="knowledge_scopes_lease",
        ),
    )

    scope_key: Mapped[str] = mapped_column(Text, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text, ForeignKey("knowledge_vaults.vault_id"))
    scope_id: Mapped[str] = mapped_column(Text)
    relative_dir: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    configuration_version: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    current_import_id: Mapped[UUID | None] = mapped_column(Uuid)
    sync_state: Mapped[str] = mapped_column(Text, server_default=text("'EMPTY'"))
    requires_new_revision: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_manifest_id: Mapped[str | None] = mapped_column(Text)
    lease_previous_state: Mapped[str | None] = mapped_column(Text)
    lease_previous_requires_new_revision: Mapped[bool | None] = mapped_column(Boolean)
    last_error_code: Mapped[str | None] = mapped_column(Text)


class KnowledgeImportToken(Base):
    __tablename__ = "knowledge_import_tokens"
    __table_args__ = (
        CheckConstraint("octet_length(token_hash) = 32", name="knowledge_import_tokens_hash"),
        CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at", name="knowledge_import_tokens_time"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KnowledgeImportTokenScope(Base):
    __tablename__ = "knowledge_import_token_scopes"

    token_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("knowledge_import_tokens.id"), primary_key=True
    )
    scope_key: Mapped[str] = mapped_column(
        Text, ForeignKey("knowledge_scopes.scope_key"), primary_key=True
    )


class KnowledgeImport(Base):
    __tablename__ = "knowledge_imports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["scope_key", "vault_id"], ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"]
        ),
        UniqueConstraint("scope_key", "export_revision", name="knowledge_imports_revision"),
        UniqueConstraint("scope_key", "id", name="knowledge_imports_scope_id"),
        UniqueConstraint("id", "vault_id", name="knowledge_imports_id_vault"),
        CheckConstraint("export_revision > 0", name="knowledge_imports_positive_revision"),
        CheckConstraint("manifest_sha256 ~ '^[0-9a-f]{64}$'", name="knowledge_imports_hash"),
        CheckConstraint("size_bytes BETWEEN 1 AND 8388608", name="knowledge_imports_size"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    manifest_id: Mapped[str] = mapped_column(Text, unique=True)
    scope_key: Mapped[str] = mapped_column(Text)
    vault_id: Mapped[str] = mapped_column(Text)
    export_revision: Mapped[int] = mapped_column(BigInteger)
    manifest_sha256: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer)
    adapter_version: Mapped[str] = mapped_column(Text)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    changes: Mapped[dict] = mapped_column(JSONB)


class KnowledgeConcept(Base):
    __tablename__ = "knowledge_concepts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_scope_key", "vault_id"],
            ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"],
        ),
        ForeignKeyConstraint(
            ["current_import_id", "vault_id", "concept_id"],
            [
                "knowledge_concept_versions.import_id",
                "knowledge_concept_versions.vault_id",
                "knowledge_concept_versions.concept_id",
            ],
            name="knowledge_concepts_current",
            use_alter=True,
        ),
        CheckConstraint(
            "NOT active OR (owner_scope_key IS NOT NULL AND current_import_id IS NOT NULL)",
            name="knowledge_concepts_active",
        ),
    )

    vault_id: Mapped[str] = mapped_column(
        Text, ForeignKey("knowledge_vaults.vault_id"), primary_key=True
    )
    concept_id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_scope_key: Mapped[str | None] = mapped_column(Text, index=True)
    current_import_id: Mapped[UUID | None] = mapped_column(Uuid)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class KnowledgeClaim(Base):
    __tablename__ = "knowledge_claims"
    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_scope_key", "vault_id"],
            ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"],
        ),
        ForeignKeyConstraint(
            ["current_import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
            name="knowledge_claims_current",
            use_alter=True,
        ),
        CheckConstraint(
            "NOT active OR (owner_scope_key IS NOT NULL AND current_import_id IS NOT NULL)",
            name="knowledge_claims_active",
        ),
    )

    vault_id: Mapped[str] = mapped_column(
        Text, ForeignKey("knowledge_vaults.vault_id"), primary_key=True
    )
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_scope_key: Mapped[str | None] = mapped_column(Text, index=True)
    current_import_id: Mapped[UUID | None] = mapped_column(Uuid)
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class KnowledgeConceptVersion(Base):
    __tablename__ = "knowledge_concept_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["import_id", "vault_id"], ["knowledge_imports.id", "knowledge_imports.vault_id"]
        ),
        ForeignKeyConstraint(
            ["vault_id", "concept_id"],
            ["knowledge_concepts.vault_id", "knowledge_concepts.concept_id"],
        ),
    )

    import_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    concept_id: Mapped[str] = mapped_column(Text, primary_key=True)
    data: Mapped[dict] = mapped_column(JSONB)


class KnowledgeSourceSnapshot(Base):
    __tablename__ = "knowledge_source_snapshots"

    vault_id: Mapped[str] = mapped_column(
        Text, ForeignKey("knowledge_vaults.vault_id"), primary_key=True
    )
    source_snapshot_id: Mapped[str] = mapped_column(Text, primary_key=True)
    data: Mapped[dict] = mapped_column(JSONB)


class KnowledgeImportSource(Base):
    __tablename__ = "knowledge_import_sources"
    __table_args__ = (
        ForeignKeyConstraint(
            ["import_id", "vault_id"], ["knowledge_imports.id", "knowledge_imports.vault_id"]
        ),
        ForeignKeyConstraint(
            ["vault_id", "source_snapshot_id"],
            [
                "knowledge_source_snapshots.vault_id",
                "knowledge_source_snapshots.source_snapshot_id",
            ],
        ),
    )

    import_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_snapshot_id: Mapped[str] = mapped_column(Text, primary_key=True)


class KnowledgeVerification(Base):
    __tablename__ = "knowledge_verifications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["vault_id", "claim_id"], ["knowledge_claims.vault_id", "knowledge_claims.claim_id"]
        ),
        UniqueConstraint("vault_id", "record_id", name="knowledge_verifications_record"),
        CheckConstraint("revision >= 0", name="knowledge_verifications_revision"),
        CheckConstraint(
            "(revision=0 AND record_id IS NULL) OR (revision>0 AND record_id IS NOT NULL)",
            name="knowledge_verifications_record_revision",
        ),
        CheckConstraint(
            "status IN ('UNVERIFIED','VERIFIED','CONTRADICTED','NEEDS_REVIEW','OUTDATED')",
            name="knowledge_verifications_status",
        ),
        CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="knowledge_verifications_hash"),
    )

    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    record_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)


class KnowledgeClaimVersion(Base):
    __tablename__ = "knowledge_claim_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["import_id", "vault_id"], ["knowledge_imports.id", "knowledge_imports.vault_id"]
        ),
        ForeignKeyConstraint(
            ["vault_id", "claim_id"], ["knowledge_claims.vault_id", "knowledge_claims.claim_id"]
        ),
        ForeignKeyConstraint(
            ["import_id", "vault_id", "concept_id"],
            [
                "knowledge_concept_versions.import_id",
                "knowledge_concept_versions.vault_id",
                "knowledge_concept_versions.concept_id",
            ],
        ),
        ForeignKeyConstraint(
            ["vault_id", "claim_id", "verification_revision"],
            [
                "knowledge_verifications.vault_id",
                "knowledge_verifications.claim_id",
                "knowledge_verifications.revision",
            ],
        ),
        CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="knowledge_claim_versions_hash"),
    )

    import_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    concept_id: Mapped[str] = mapped_column(Text)
    verification_revision: Mapped[int] = mapped_column(BigInteger)
    content_hash: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)


class KnowledgeClaimSource(Base):
    __tablename__ = "knowledge_claim_sources"
    __table_args__ = (
        ForeignKeyConstraint(
            ["import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
        ),
        ForeignKeyConstraint(
            ["import_id", "vault_id", "source_snapshot_id"],
            [
                "knowledge_import_sources.import_id",
                "knowledge_import_sources.vault_id",
                "knowledge_import_sources.source_snapshot_id",
            ],
        ),
    )

    import_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_snapshot_id: Mapped[str] = mapped_column(Text, primary_key=True)


class CorrectionStudyApproval(Base):
    __tablename__ = "correction_study_approvals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
        ),
        ForeignKeyConstraint(
            ["vault_id", "issue_id"], ["review_issues.vault_id", "review_issues.issue_id"]
        ),
        CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="correction_study_hash"),
    )
    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    issue_id: Mapped[str] = mapped_column(Text, primary_key=True)
    import_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    request_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("review_decisions.request_id"))
    content_hash: Mapped[str] = mapped_column(Text)
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class KnowledgeBlock(Base):
    __tablename__ = "knowledge_blocks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["vault_id", "claim_id", "issue_id", "study_import_id"],
            [
                "correction_study_approvals.vault_id",
                "correction_study_approvals.claim_id",
                "correction_study_approvals.issue_id",
                "correction_study_approvals.import_id",
            ],
            name="knowledge_block_study",
        ),
        ForeignKeyConstraint(
            ["first_seen_import_id", "vault_id", "claim_id"],
            [
                "knowledge_claim_versions.import_id",
                "knowledge_claim_versions.vault_id",
                "knowledge_claim_versions.claim_id",
            ],
        ),
    )

    vault_id: Mapped[str] = mapped_column(Text, primary_key=True)
    claim_id: Mapped[str] = mapped_column(Text, primary_key=True)
    issue_id: Mapped[str] = mapped_column(Text, primary_key=True)
    first_seen_import_id: Mapped[UUID] = mapped_column(Uuid)
    study_import_id: Mapped[UUID | None] = mapped_column(Uuid)


class ReviewIssue(Base):
    __tablename__ = "review_issues"
    __table_args__ = (
        UniqueConstraint("vault_id", "issue_id", name="review_issue_identity"),
        ForeignKeyConstraint(
            ["scope_key", "vault_id"], ["knowledge_scopes.scope_key", "knowledge_scopes.vault_id"]
        ),
        CheckConstraint("version > 0 AND revision > 0", name="review_issue_versions"),
        CheckConstraint(
            "status IN ('OPEN','DEFERRED','DISPUTED','APPROVED','CONFLICT','RESOLVED')",
            name="review_issue_status",
        ),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    vault_id: Mapped[str] = mapped_column(Text)
    scope_key: Mapped[str] = mapped_column(Text)
    issue_id: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(BigInteger)
    version: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text)


class ReviewProposal(Base):
    __tablename__ = "review_proposals"
    __table_args__ = (
        CheckConstraint(
            "revision > 0 AND manifest_hash ~ '^[0-9a-f]{64}$' AND patch_hash ~ '^[0-9a-f]{64}$'",
            name="review_proposal_integrity",
        ),
    )
    issue_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("review_issues.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    manifest_id: Mapped[str] = mapped_column(Text, unique=True)
    manifest_hash: Mapped[str] = mapped_column(Text)
    import_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("knowledge_imports.id"))
    patch_hash: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ReviewDecision(Base):
    """승인 결정 한 건이 불변 제안을 가리키는 정정 요청 한 건입니다."""

    __tablename__ = "review_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["issue_id", "revision"], ["review_proposals.issue_id", "review_proposals.revision"]
        ),
        UniqueConstraint("issue_id", "revision", "action", name="review_decision_once"),
        CheckConstraint(
            "version > 0 AND ((action = 'APPROVE' AND request_id IS NOT NULL "
            "AND request_status IS NOT NULL AND request_status IN ('PENDING_EXECUTION',"
            "'APPLYING','SYNCING','FAILED_CONFLICT','FAILED_RETRYABLE','COMPLETED')) "
            "OR (action IN ('DEFER','DISPUTE') AND request_id IS NULL AND request_status IS NULL))",
            name="review_request_state",
        ),
        CheckConstraint(
            "(action = 'DISPUTE') = (reason IS NOT NULL)", name="review_decision_reason"
        ),
    )
    issue_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[UUID | None] = mapped_column(Uuid, unique=True)
    request_status: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CorrectionResult(Base):
    __tablename__ = "correction_results"
    __table_args__ = (
        CheckConstraint(
            "sequence > 0 AND manifest_hash ~ '^[0-9a-f]{64}$'", name="correction_result_integrity"
        ),
    )
    request_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("review_decisions.request_id"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    manifest_id: Mapped[str] = mapped_column(Text, unique=True)
    manifest_hash: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    confirmed_import_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("knowledge_imports.id")
    )
