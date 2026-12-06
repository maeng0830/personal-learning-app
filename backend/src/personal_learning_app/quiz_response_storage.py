"""호출자 트랜잭션에서 불변 답변 원본을 저장합니다."""

import json
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning import LearningParameters
from personal_learning_app.learning_llm import GenerationSlot, validate_slot_item
from personal_learning_app.learning_models import (
    DailySession,
    LearningControl,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_knowledge import require_item_knowledge
from personal_learning_app.quiz_response import validate_submission
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    _require_flushed_quiz_state,
)


def get_response(session: Session, *, item_id: UUID) -> QuizResponse | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(QuizResponse)
            .where(QuizResponse.item_id == item_id)
            .execution_options(populate_existing=True)
        )


def _check_open(session: Session, daily: DailySession, item: QuizItem) -> None:
    now = _now(session)
    if session_window(now)[0] != daily.session_date or now >= daily.deadline_at:
        raise QuizStorageError("DATE_CHANGED")
    if daily.published_at is None or daily.status not in {"READY", "IN_PROGRESS"}:
        raise QuizStorageError("SESSION_CLOSED")
    if item.invalidated_at is not None:
        raise QuizStorageError("ITEM_INVALIDATED")


def store_response(session: Session, item_id: UUID, value: object) -> QuizResponse:
    """현재 게이트를 통과한 새 답변만 저장합니다. 채점/job은 호출자가 같은 트랜잭션에 연결합니다."""
    require_transaction(session)
    try:
        submission = validate_submission(value)
    except ValidationError, ValueError, TypeError:
        raise QuizStorageError("INVALID_ANSWER") from None
    with session.no_autoflush:
        lock_knowledge_state(session)
        control = _lock_control(session)
        existing = session.scalar(
            select(QuizResponse)
            .where(QuizResponse.submission_key == submission.submission_key)
            .execution_options(populate_existing=True)
        )
        answer = submission.answer.model_dump(mode="json")
        if existing is not None:
            if (
                existing.item_id != item_id
                or existing.question_version != submission.question_version
                or existing.confidence != submission.confidence
                or existing.answer != answer
            ):
                raise QuizStorageError("SUBMISSION_CONFLICT")
            return existing
        if control.recovery_required:
            raise QuizStorageError("RECOVERY_REQUIRED")
        daily = session.scalar(
            select(DailySession)
            .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
            .join(QuizSlot, QuizSlot.generation_job_id == QuizGenerationJob.id)
            .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
            .where(QuizItem.id == item_id)
            .with_for_update(of=DailySession)
            .execution_options(populate_existing=True)
        )
        if daily is None:
            raise QuizStorageError("ITEM_NOT_FOUND")
        item = session.scalar(
            select(QuizItem)
            .where(QuizItem.id == item_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if get_response(session, item_id=item_id) is not None:
            raise QuizStorageError("ALREADY_ANSWERED")
        _check_open(session, daily, item)
        require_item_knowledge(session, item.id)
        slot = session.scalar(
            select(QuizSlot)
            .where(QuizSlot.id == item.slot_id)
            .execution_options(populate_existing=True)
        )
        try:
            selected = GenerationSlot.model_validate_json(json.dumps(slot.input_snapshot))
            validate_slot_item(selected, item.data)
            LearningParameters.model_validate_json(json.dumps(item.parameters_snapshot))
        except ValidationError, ValueError, TypeError:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID") from None
        if (
            slot.status != "VALIDATED"
            or item.version != submission.question_version
            or item.estimated_b != selected.item_estimated_b
        ):
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
        if item.format != submission.answer.format or (
            item.format == "MCQ"
            and answer["choice_id"] not in {choice["choice_id"] for choice in item.data["choices"]}
        ):
            raise QuizStorageError("INVALID_ANSWER")
        claims = session.scalars(
            select(QuizItemClaim)
            .where(QuizItemClaim.item_id == item_id)
            .order_by(QuizItemClaim.vault_id, QuizItemClaim.claim_id)
            .execution_options(populate_existing=True)
        ).all()
        if {
            (c.vault_id, c.claim_id, c.import_id, c.content_hash, c.verification_revision)
            for c in claims
        } != {
            (
                c.vault_id,
                c.claim.claim_id,
                c.import_id,
                c.claim.claim_content_hash,
                c.claim.verification.revision,
            )
            for c in selected.claims
        }:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
        if any(
            c.claim_snapshot
            != next(
                context.claim.model_dump(mode="json")
                for context in selected.claims
                if context.vault_id == c.vault_id and context.claim.claim_id == c.claim_id
            )
            for c in claims
        ):
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
        if control.next_receipt_seq == 2**63 - 1:
            raise QuizStorageError("RECEIPT_EXHAUSTED")
        now = _now(session)
        response = session.scalar(
            insert(QuizResponse)
            .values(
                id=uuid4(),
                item_id=item_id,
                submission_key=submission.submission_key,
                question_version=submission.question_version,
                confidence=submission.confidence,
                receipt_seq=control.next_receipt_seq,
                accepted_at=now,
                answer=answer,
                input_snapshot={
                    "schema_version": 1,
                    "slot": slot.input_snapshot,
                    "item": item.data,
                    "item_estimated_b": item.estimated_b,
                    "parameters": item.parameters_snapshot,
                    "contribution_weight": 1,
                    "claims": [
                        dict(
                            vault_id=c.vault_id,
                            claim_id=c.claim_id,
                            import_id=str(c.import_id),
                            content_hash=c.content_hash,
                            verification_revision=c.verification_revision,
                            claim=c.claim_snapshot,
                        )
                        for c in claims
                    ],
                },
            )
            .returning(QuizResponse)
        )
        session.execute(
            update(LearningControl)
            .where(LearningControl.id == 1)
            .values(next_receipt_seq=control.next_receipt_seq + 1)
        )
        _check_open(session, daily, item)
        require_item_knowledge(session, item.id)
        return response
