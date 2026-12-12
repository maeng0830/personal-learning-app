"""현재 지식의 출제 자격과 서비스 공통 잠금입니다. 승인·학습 이벤트는 생성하지 않습니다."""

from datetime import UTC

from pydantic import ValidationError
from sqlalchemy import and_, exists, func, select, text
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge import Claim, Concept, Objective
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    CorrectionStudyApproval,
    KnowledgeBlock,
    KnowledgeClaim,
    KnowledgeClaimSource,
    KnowledgeClaimVersion,
    KnowledgeConcept,
    KnowledgeConceptVersion,
    KnowledgeScope,
    KnowledgeVault,
    KnowledgeVerification,
)


def lock_knowledge_state(session: Session) -> None:
    """전용 쓰기 트랜잭션에서 control/job보다 먼저 호출합니다."""
    require_transaction(session)
    with session.no_autoflush:
        # 새 Vault/scope 등록의 phantom을 막습니다. scope 테이블 잠금은 import와 교착합니다.
        session.execute(text("LOCK TABLE knowledge_vaults IN SHARE MODE"))
        session.scalars(
            select(KnowledgeVault.vault_id).order_by(KnowledgeVault.vault_id).with_for_update()
        ).all()
        session.scalars(
            select(KnowledgeScope.scope_key).order_by(KnowledgeScope.scope_key).with_for_update()
        ).all()


def claim_eligibility(
    session: Session, *, scope_key: str, claim_id: str, objective: Objective | None
) -> dict:
    # 여러 SELECT 사이에 import가 commit돼 서로 다른 FULL을 섞지 않도록 한 문장으로 읽습니다.
    sources = (
        select(func.array_agg(KnowledgeClaimSource.source_snapshot_id))
        .where(
            KnowledgeClaimSource.import_id == KnowledgeClaimVersion.import_id,
            KnowledgeClaimSource.vault_id == KnowledgeClaimVersion.vault_id,
            KnowledgeClaimSource.claim_id == KnowledgeClaimVersion.claim_id,
        )
        .correlate(KnowledgeClaimVersion)
        .scalar_subquery()
    )
    blocks = (
        KnowledgeBlock.vault_id == KnowledgeClaim.vault_id,
        KnowledgeBlock.claim_id == KnowledgeClaim.claim_id,
    )
    approved = (
        exists()
        .where(
            CorrectionStudyApproval.vault_id == KnowledgeBlock.vault_id,
            CorrectionStudyApproval.claim_id == KnowledgeBlock.claim_id,
            CorrectionStudyApproval.issue_id == KnowledgeBlock.issue_id,
            CorrectionStudyApproval.import_id == KnowledgeBlock.study_import_id,
            CorrectionStudyApproval.content_hash == KnowledgeClaimVersion.content_hash,
        )
        .correlate(KnowledgeBlock, KnowledgeClaimVersion)
    )
    blocked = exists().where(*blocks, ~approved).correlate(KnowledgeClaim, KnowledgeClaimVersion)
    query = (
        select(
            KnowledgeScope,
            KnowledgeClaim,
            KnowledgeClaimVersion,
            KnowledgeConcept,
            KnowledgeConceptVersion,
            KnowledgeVerification,
            func.clock_timestamp(),
            sources,
            blocked,
            exists().where(*blocks),
        )
        .select_from(KnowledgeScope)
        .outerjoin(
            KnowledgeClaim,
            and_(
                KnowledgeClaim.vault_id == KnowledgeScope.vault_id,
                KnowledgeClaim.claim_id == claim_id,
            ),
        )
        .outerjoin(
            KnowledgeClaimVersion,
            and_(
                KnowledgeClaimVersion.import_id == KnowledgeClaim.current_import_id,
                KnowledgeClaimVersion.vault_id == KnowledgeClaim.vault_id,
                KnowledgeClaimVersion.claim_id == KnowledgeClaim.claim_id,
            ),
        )
        .outerjoin(
            KnowledgeConcept,
            and_(
                KnowledgeConcept.vault_id == KnowledgeClaimVersion.vault_id,
                KnowledgeConcept.concept_id == KnowledgeClaimVersion.concept_id,
            ),
        )
        .outerjoin(
            KnowledgeConceptVersion,
            and_(
                KnowledgeConceptVersion.import_id == KnowledgeConcept.current_import_id,
                KnowledgeConceptVersion.vault_id == KnowledgeConcept.vault_id,
                KnowledgeConceptVersion.concept_id == KnowledgeConcept.concept_id,
            ),
        )
        .outerjoin(
            KnowledgeVerification,
            and_(
                KnowledgeVerification.vault_id == KnowledgeClaimVersion.vault_id,
                KnowledgeVerification.claim_id == KnowledgeClaimVersion.claim_id,
                KnowledgeVerification.revision == KnowledgeClaimVersion.verification_revision,
            ),
        )
        .where(KnowledgeScope.scope_key == scope_key)
        .execution_options(populate_existing=True)
    )
    with session.no_autoflush:
        row = session.execute(query).one_or_none()
    if row is None:
        raise KnowledgeImportError("SCOPE_NOT_FOUND")
    (
        scope,
        identity,
        version,
        concept,
        concept_version,
        verification,
        now,
        source_ids,
        blocking,
        has_blocks,
    ) = row
    if identity is None:
        raise KnowledgeImportError("CLAIM_NOT_FOUND")
    reasons = []
    result = {
        "scope_key": scope.scope_key,
        "vault_id": scope.vault_id,
        "claim_id": identity.claim_id,
        "objective": objective,
        "evaluated_at": now.astimezone(UTC).isoformat(),
        "head_import_id": str(scope.current_import_id) if scope.current_import_id else None,
        "claim_import_id": str(version.import_id) if version else None,
        "claim_content_hash": version.content_hash if version else None,
        "verification_revision": version.verification_revision if version else None,
        "eligible": False,
        "reasons": reasons,
    }
    if not scope.enabled:
        reasons.append("SCOPE_DISABLED")
    if scope.sync_state != "READY" or scope.requires_new_revision:
        reasons.append("SYNC_NOT_READY")
    if (
        not identity.active
        or identity.owner_scope_key != scope_key
        or identity.current_import_id != scope.current_import_id
        or version is None
        or concept is None
        or not concept.active
        or concept.owner_scope_key != scope_key
        or concept.current_import_id != scope.current_import_id
        or concept_version is None
    ):
        reasons.append("CLAIM_INACTIVE")
    if version is None or concept_version is None:
        return result
    try:
        claim = Claim.model_validate(version.data)
        definition = Concept.model_validate(concept_version.data)
    except ValidationError:
        reasons.append("KNOWLEDGE_INVALID")
        return result
    if (
        claim.claim_id != identity.claim_id
        or claim.claim_content_hash != version.content_hash
        or claim.concept_id != definition.concept_id
        or claim.concept_id != version.concept_id
    ):
        reasons.append("KNOWLEDGE_INVALID")
        return result
    if objective is not None and objective not in definition.learning_objectives:
        reasons.append("OBJECTIVE_NOT_ALLOWED")
    study = claim.study
    if (
        not study.quiz_eligible
        or study.provenance in {"AGENT_RESEARCHED", "EXTERNAL_IMPORTED"}
        or (
            study.provenance == "USER_AUTHORED"
            and (not source_ids or set(source_ids) != set(study.source_snapshot_ids))
        )
    ):
        reasons.append("NOT_STUDIED")
    if study.claim_content_hash != version.content_hash:
        reasons.append("STUDY_CONTENT_CHANGED")
    if study.provenance == "USER_APPROVED" and (not has_blocks or blocking):
        reasons.append("APPROVAL_REQUIRED")
    current = claim.verification
    if (
        verification is None
        or verification.revision != current.revision
        or verification.record_id != current.record_id
        or verification.status != "VERIFIED"
        or verification.content_hash != version.content_hash
        or verification.data != version.data["verification"]
        or current.status != "VERIFIED"
        or current.revision <= 0
        or current.checked_at is None
        or current.checked_at > now
        or not any(evidence.kind != "OTHER" for evidence in current.evidence)
    ):
        reasons.append("NOT_VERIFIED")
    if current.valid_until is not None and current.valid_until <= now:
        reasons.append("EVIDENCE_EXPIRED")
    if blocking or claim.blocking_issue_refs:
        reasons.append("BLOCKING_ISSUE")
    result["eligible"] = not reasons
    return result
