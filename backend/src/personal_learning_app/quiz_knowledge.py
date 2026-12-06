"""고정 문항과 현재 지식의 사용 가능성을 판정합니다. 조회 중에는 쓰지 않습니다."""

import json
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import KnowledgeClaim, KnowledgeClaimVersion
from personal_learning_app.learning import LearningUnitKey
from personal_learning_app.learning_llm import ClaimContext, GenerationSlot
from personal_learning_app.learning_models import QuizItem, QuizItemClaim, QuizSlot
from personal_learning_app.quiz_storage import QuizStorageError, _require_flushed_quiz_state


@dataclass(frozen=True)
class KnowledgeUse:
    reasons: tuple[str, ...] = ()
    permanent_reason: str | None = None

    @property
    def available(self) -> bool:
        return not self.reasons


def claim_knowledge_use(
    session: Session, fixed: ClaimContext, unit: LearningUnitKey
) -> KnowledgeUse:
    """호출자는 일관된 읽기 snapshot 또는 먼저 획득한 지식 잠금을 사용합니다."""
    identity = session.get(
        KnowledgeClaim, (fixed.vault_id, fixed.claim.claim_id), populate_existing=True
    )
    if identity is None or identity.owner_scope_key is None:
        return KnowledgeUse(("CLAIM_INACTIVE",), "CLAIM_INACTIVE")
    try:
        gate = claim_eligibility(
            session,
            scope_key=identity.owner_scope_key,
            claim_id=identity.claim_id,
            objective=unit.objective,
        )
    except KnowledgeImportError:
        return KnowledgeUse(("KNOWLEDGE_UNAVAILABLE",))
    version = session.get(
        KnowledgeClaimVersion,
        (identity.current_import_id, identity.vault_id, identity.claim_id),
        populate_existing=True,
    )
    reasons = list(gate["reasons"])
    permanent = None
    if "CLAIM_INACTIVE" in reasons:
        permanent = "CLAIM_INACTIVE"
    elif version is not None and version.content_hash != fixed.claim.claim_content_hash:
        reasons.append("CLAIM_CONTENT_CHANGED")
        permanent = "CLAIM_CONTENT_CHANGED"
    elif "BLOCKING_ISSUE" in reasons:
        permanent = "BLOCKING_ISSUE"
    elif version is not None and version.data.get("verification", {}).get("status") in {
        "UNVERIFIED",
        "CONTRADICTED",
        "NEEDS_REVIEW",
        "OUTDATED",
    }:
        permanent = "VERIFICATION_WITHDRAWN"
    if version is None or version.concept_id != unit.concept_id or fixed.vault_id != unit.vault_id:
        reasons.append("KNOWLEDGE_CONTEXT_CHANGED")
    return KnowledgeUse(tuple(dict.fromkeys(reasons)), permanent)


def item_knowledge_use(
    session: Session,
    item_id: UUID,
    *,
    _claim_cache: dict[tuple[str, str, str, LearningUnitKey], KnowledgeUse] | None = None,
) -> KnowledgeUse:
    """지식 잠금/읽기 snapshot을 사용합니다. 캐시는 단일 import의 영구효력 판정 전용입니다."""
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        row = session.execute(
            select(QuizItem, QuizSlot)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .where(QuizItem.id == item_id)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if row is None:
            raise QuizStorageError("ITEM_NOT_FOUND")
        item, slot = row
        if item.invalidated_at is not None:
            return KnowledgeUse(("ITEM_INVALIDATED",), item.invalidation_reason)
        try:
            selected = GenerationSlot.model_validate_json(json.dumps(slot.input_snapshot))
        except ValidationError:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID") from None
        claims = session.scalars(
            select(QuizItemClaim)
            .where(QuizItemClaim.item_id == item.id)
            .order_by(QuizItemClaim.vault_id, QuizItemClaim.claim_id)
            .execution_options(populate_existing=True)
        ).all()
        expected = {
            (c.vault_id, c.claim.claim_id): (
                c.import_id,
                c.claim.claim_content_hash,
                c.claim.verification.revision,
                c.claim.model_dump(mode="json"),
            )
            for c in selected.claims
        }
        actual = {
            (c.vault_id, c.claim_id): (
                c.import_id,
                c.content_hash,
                c.verification_revision,
                c.claim_snapshot,
            )
            for c in claims
        }
        if actual != expected:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
        uses = []
        for fixed in selected.claims:
            key = (
                fixed.vault_id,
                fixed.claim.claim_id,
                fixed.claim.claim_content_hash,
                selected.unit,
            )
            if _claim_cache is not None and key in _claim_cache:
                use = _claim_cache[key]
            else:
                use = claim_knowledge_use(session, fixed, selected.unit)
                if _claim_cache is not None:
                    _claim_cache[key] = use
            uses.append(use)
        return KnowledgeUse(
            tuple(dict.fromkeys(reason for use in uses for reason in use.reasons)),
            next((use.permanent_reason for use in uses if use.permanent_reason), None),
        )


def require_item_knowledge(session: Session, item_id: UUID) -> None:
    if not item_knowledge_use(session, item_id).available:
        raise QuizStorageError("ITEM_KNOWLEDGE_PENDING")
