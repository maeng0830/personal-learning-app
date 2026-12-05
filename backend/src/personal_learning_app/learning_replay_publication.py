"""연결 밖에서 전체 replay를 계산하고 최신 입력에만 결과를 원자적으로 게시합니다."""

from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    KnowledgeClaim,
    KnowledgeClaimVersion,
    KnowledgeScope,
    KnowledgeVault,
)
from personal_learning_app.learning import LearningProjection, replay_learning
from personal_learning_app.learning_models import (
    LearningControl,
    LearningReplayJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
)
from personal_learning_app.learning_projection_storage import (
    _replace_learning_projection,
    _validated_projection,
)
from personal_learning_app.learning_replay_input import (
    LearningReplayInput,
    load_learning_replay_input,
)
from personal_learning_app.learning_replay_storage import (
    LearningReplayClaim,
    _check_replay_execution,
    _knowledge_heads,
    _lock_replay,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now


@dataclass(frozen=True)
class LearningReplayCalculation:
    source: LearningReplayInput
    projection: LearningProjection


def calculate_learning_replay(
    engine: Engine, claim: LearningReplayClaim
) -> LearningReplayCalculation:
    source = load_learning_replay_input(engine, claim)
    # 입력 읽기의 연결과 트랜잭션이 닫힌 뒤 순수 CPU 계산을 시작합니다.
    return LearningReplayCalculation(source, replay_learning(source.observations))


def _check_current_knowledge(session, observations):
    checked = set()
    for observation in observations:
        if not observation.valid or observation.score is None:
            continue
        response, item = session.execute(
            select(QuizResponse, QuizItem)
            .join(QuizItem, QuizItem.id == QuizResponse.item_id)
            .where(QuizResponse.id == observation.response_id)
            .execution_options(populate_existing=True)
        ).one()
        claims = session.scalars(
            select(QuizItemClaim)
            .where(QuizItemClaim.item_id == item.id)
            .order_by(QuizItemClaim.vault_id, QuizItemClaim.claim_id)
            .execution_options(populate_existing=True)
        ).all()
        fixed = [
            dict(
                vault_id=c.vault_id,
                claim_id=c.claim_id,
                import_id=str(c.import_id),
                content_hash=c.content_hash,
                verification_revision=c.verification_revision,
                claim=c.claim_snapshot,
            )
            for c in claims
        ]
        if (
            item.invalidated_at is not None
            or not claims
            or fixed != response.input_snapshot.get("claims")
        ):
            raise QuizStorageError("REPLAY_KNOWLEDGE_PENDING")
        for fixed_claim in claims:
            key = (
                fixed_claim.vault_id,
                fixed_claim.claim_id,
                fixed_claim.content_hash,
                observation.unit,
            )
            if key in checked:
                continue
            identity = session.get(
                KnowledgeClaim, (fixed_claim.vault_id, fixed_claim.claim_id), populate_existing=True
            )
            if identity is None:
                raise QuizStorageError("REPLAY_KNOWLEDGE_PENDING")
            try:
                gate = claim_eligibility(
                    session,
                    scope_key=identity.owner_scope_key,
                    claim_id=identity.claim_id,
                    objective=observation.unit.objective,
                )
            except KnowledgeImportError:
                raise QuizStorageError("REPLAY_KNOWLEDGE_PENDING") from None
            version = session.get(
                KnowledgeClaimVersion,
                (identity.current_import_id, identity.vault_id, identity.claim_id),
                populate_existing=True,
            )
            # 일시 차단·비활성화·단순 근거 만료는 이미 수락한 학습 효과를 철회하지 않습니다.
            if (
                set(gate["reasons"]) - {"SCOPE_DISABLED", "SYNC_NOT_READY", "EVIDENCE_EXPIRED"}
                or gate["claim_content_hash"] != fixed_claim.content_hash
                or version is None
                or version.vault_id != observation.unit.vault_id
                or version.concept_id != observation.unit.concept_id
            ):
                raise QuizStorageError("REPLAY_KNOWLEDGE_PENDING")
            checked.add(key)


def publish_learning_replay(session: Session, calculation: LearningReplayCalculation) -> None:
    """전용 루트 트랜잭션에서 서비스가 계산한 결과를 게시합니다. 오류 시 전체 rollback합니다."""
    require_transaction(session)
    projection = _validated_projection(calculation.projection)
    observations = calculation.source.observations
    valid = [o for o in observations if o.valid and o.score is not None]
    if Counter(o.unit for o in valid) != {
        s.unit: s.effective_answer_count for s in projection.units
    } or Counter(o.recipe for o in valid) != {
        s.recipe: s.effective_answer_count for s in projection.recipes
    }:
        raise QuizStorageError("LEARNING_PROJECTION_INVALID")
    claim = calculation.source.claim
    with session.no_autoflush:
        if session.new or session.deleted or any(session.is_modified(row) for row in session.dirty):
            raise QuizStorageError("PENDING_QUIZ_CHANGES")
        # 새 Vault/scope 등록의 phantom을 막습니다. scope 테이블 잠금은 import와 교착합니다.
        session.execute(text("LOCK TABLE knowledge_vaults IN SHARE MODE"))
        session.scalars(
            select(KnowledgeVault.vault_id).order_by(KnowledgeVault.vault_id).with_for_update()
        ).all()
        session.scalars(
            select(KnowledgeScope.scope_key).order_by(KnowledgeScope.scope_key).with_for_update()
        ).all()
        control, job = _lock_replay(session, claim.job_id)
        _check_replay_execution(session, control, job, claim)
        if (
            control.source_version != claim.target_source_version
            or _knowledge_heads(session) != claim.knowledge_heads
        ):
            raise QuizStorageError("REPLAY_INPUT_CHANGED")
        deadline = job.lease_expires_at
        _check_current_knowledge(session, observations)
        _replace_learning_projection(
            session, projection, source_version=claim.target_source_version
        )
        session.execute(
            update(LearningControl)
            .where(LearningControl.id == 1)
            .values(
                published_source_version=claim.target_source_version,
                projection_rebuild_required=False,
            )
        )
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == job.id)
            .values(status="SUCCEEDED", execution_token=None, lease_expires_at=None)
        )
        if _now(session) >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
