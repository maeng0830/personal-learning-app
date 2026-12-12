"""비공개 생성 결과를 검사하고 세션과 작업을 한 트랜잭션으로 마감합니다."""

import json
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning_llm import validate_slot_item
from personal_learning_app.learning_models import (
    DailySession,
    GenerationRequestSlot,
    QuizGenerationJob,
    QuizItem,
    QuizSlot,
)
from personal_learning_app.quiz import GenerationPlan, session_window
from personal_learning_app.quiz_generation_execution import GenerationExecutionClaim
from personal_learning_app.quiz_generation_quality import (
    question_fingerprint,
    recent_question_fingerprints,
)
from personal_learning_app.quiz_generation_requests import _last_attempt, _load_request, _result
from personal_learning_app.quiz_generation_retry import _inspect
from personal_learning_app.quiz_generation_service import (
    _check_current_knowledge,
    _context,
    generation_window,
)
from personal_learning_app.quiz_item_storage import (
    _check_date,
    _lock_generation_context,
    get_quiz_item,
    store_generated_item,
)
from personal_learning_app.quiz_knowledge import claim_knowledge_use, item_knowledge_use
from personal_learning_app.quiz_storage import QuizStorageError, _now


@dataclass(frozen=True)
class GenerationFinalization:
    job_id: UUID
    session_id: UUID
    generation_status: str
    item_ids: tuple[UUID, ...]
    closed_reason: str | None


def _check_drafts(session, claim, plan, *, job_id=None):
    job_id = claim.job_id if claim is not None else job_id
    slots = session.scalars(
        select(QuizSlot)
        .where(QuizSlot.generation_job_id == job_id, QuizSlot.status == "VALIDATED")
        .order_by(QuizSlot.slot_no)
    ).all()
    items, results = [], {}
    for slot in slots:
        item_id = session.scalar(select(QuizItem.id).where(QuizItem.slot_id == slot.id))
        stored = get_quiz_item(session, item_id) if item_id else None
        if stored is None or stored.item.invalidated_at is not None:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        item = stored.item
        link = session.scalar(
            select(GenerationRequestSlot)
            .where(GenerationRequestSlot.slot_id == slot.id)
            .order_by(GenerationRequestSlot.quality_round.desc())
            .limit(1)
        )
        if link is None:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        if link.request_id not in results:
            request = _load_request(session, job_id, plan, link.request_id)
            last = _last_attempt(session, link.request_id)
            if (
                last is not None
                and claim is not None
                and last.status == "STARTED"
                and last.execution_token == claim.execution_token
            ):
                raise QuizStorageError("GENERATION_NOT_COMPLETE")
            if last is None or last.status != "RESPONDED":
                raise QuizStorageError("GENERATION_DRAFT_PENDING")
            results[link.request_id] = {
                value["slot_no"]: value for value in _result(request, last.result)["items"]
            }
        if results[link.request_id].get(slot.slot_no) != item.data:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        selected = next(s for s in plan.slots if s.slot_no == slot.slot_no)
        if claim is not None:
            # 정상 완료는 기존 저장 함수의 멱등 분기로 점유와 입력을 재검사합니다.
            store_generated_item(
                session,
                job_id,
                slot.slot_no,
                item.data,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
            )
        else:
            # 지식 철회에 따른 종료는 실행 점유를 가장하지 않고 완성된 초안만 검사합니다.
            try:
                validate_slot_item(selected, item.data)
            except ValidationError, ValueError:
                raise QuizStorageError("INVALID_ITEM") from None
            if (
                slot.input_snapshot != selected.model_dump(mode="json")
                or item.parameters_snapshot != plan.parameters.model_dump(mode="json")
                or item.estimated_b != selected.item_estimated_b
            ):
                raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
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
            for c in stored.claims
        }
        if actual != expected or item.format != selected.recipe.format or item.version != 1:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
        items.append(item)
    if not items:
        return (), None
    numbers = {slot.slot_no for slot in slots}
    publication_plan = plan.model_copy(
        update={"slots": tuple(s for s in plan.slots if s.slot_no in numbers)}
    )
    _check_current_knowledge(session, publication_plan)
    seen = recent_question_fingerprints(session, job_id, _now(session))
    for item in items:
        fingerprint = question_fingerprint(item.data)
        if fingerprint in seen:
            raise QuizStorageError("GENERATION_QUALITY_PENDING")
        seen.add(fingerprint)
    return tuple(item.id for item in items), publication_plan


def generation_knowledge_uses(session, plan):
    return tuple(
        claim_knowledge_use(session, fixed, slot.unit)
        for slot in plan.slots
        for fixed in slot.claims
    )


def close_generation_for_knowledge(session: Session, job_id: UUID) -> GenerationFinalization | None:
    """영구 근거 철회 시 완성된 안전 문항만 공개하고 같은 날 생성을 종료합니다."""
    require_transaction(session)
    with session.no_autoflush:
        lock_knowledge_state(session)
        control, daily, job = _lock_generation_context(session, job_id)
        if (
            daily.published_at is not None
            or daily.status != "PLANNED"
            or job.status
            not in {"QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY"}
            or (job.status == "BLOCKED_BY_RECOVERY" and job.recovery_approved_at is None)
        ):
            return None
        if job.recovery_epoch != control.recovery_epoch:
            raise QuizStorageError("EXECUTION_REPLACED")
        _check_date(session, daily)
        try:
            plan = GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
        except ValidationError, ValueError:
            raise QuizStorageError("GENERATION_PLAN_INVALID") from None
        if (
            len(plan.slots) != daily.planned_count
            or session_window(plan.selected_at)[0] != daily.session_date
        ):
            raise QuizStorageError("GENERATION_PLAN_INVALID")
        if not any(use.permanent_reason for use in generation_knowledge_uses(session, plan)):
            return None
        for slot in session.scalars(select(QuizSlot).where(QuizSlot.generation_job_id == job.id)):
            item_id = session.scalar(select(QuizItem.id).where(QuizItem.slot_id == slot.id))
            safe = (
                slot.status == "VALIDATED"
                and item_id is not None
                and item_knowledge_use(session, item_id).available
            )
            if not safe:
                session.execute(
                    update(QuizSlot).where(QuizSlot.id == slot.id).values(status="EXCLUDED")
                )
        item_ids, publication_plan = _check_drafts(session, None, plan, job_id=job.id)
        now = _now(session)
        generation = "PARTIAL" if item_ids else "EMPTY"
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily.id)
            .values(
                status="READY" if item_ids else "NO_VALID_ITEMS",
                generation_status=generation,
                published_at=now if item_ids else None,
                closed_at=None if item_ids else now,
                closed_reason=None if item_ids else "KNOWLEDGE_CHANGED",
            )
        )
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(
                status="SUCCEEDED" if item_ids else "CANCELLED",
                execution_token=None,
                lease_expires_at=None,
                recovery_previous_status=None,
            )
        )
        if publication_plan is not None:
            _check_current_knowledge(session, publication_plan)
        _check_date(session, daily)
        return GenerationFinalization(job.id, daily.id, generation, item_ids, "KNOWLEDGE_CHANGED")


def _store_completion(session, daily, job, item_ids, now, *, empty_reason):
    status = (
        ("READY" if len(item_ids) == daily.planned_count else "PARTIAL") if item_ids else "FAILED"
    )
    reason = None if item_ids else empty_reason
    session.execute(
        update(QuizSlot)
        .where(QuizSlot.generation_job_id == job.id, QuizSlot.status.in_(("PENDING", "GENERATING")))
        .values(status="EXCLUDED")
    )
    session.execute(
        update(DailySession)
        .where(DailySession.id == daily.id)
        .values(
            status="READY" if item_ids else "FAILED",
            generation_status=status,
            published_at=now if item_ids else None,
            closed_at=None if item_ids else now,
            closed_reason=reason,
        )
    )
    session.execute(
        update(QuizGenerationJob)
        .where(QuizGenerationJob.id == job.id)
        .values(
            status="SUCCEEDED" if item_ids else "FAILED",
            execution_token=None,
            lease_expires_at=None,
            recovery_previous_status=None,
        )
    )
    return GenerationFinalization(job.id, daily.id, status, item_ids, reason)


def finalize_blocked_generation(session: Session, job_id: UUID) -> GenerationFinalization | None:
    """남은 호출이 없는 승인된 보류 작업만 같은 원장으로 마감합니다."""
    require_transaction(session)
    with session.no_autoflush:
        lock_knowledge_state(session)
        control, daily, job = _lock_generation_context(session, job_id)
        if (
            job.status not in {"BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY"}
            or (job.status == "BLOCKED_BY_RECOVERY" and job.recovery_approved_at is None)
            or daily.status != "PLANNED"
            or daily.published_at is not None
        ):
            return None
        if job.recovery_epoch != control.recovery_epoch:
            raise QuizStorageError("EXECUTION_REPLACED")
        _check_date(session, daily)
        try:
            plan = GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
        except ValidationError, ValueError:
            raise QuizStorageError("GENERATION_PLAN_INVALID") from None
        if (
            len(plan.slots) != daily.planned_count
            or session_window(plan.selected_at)[0] != daily.session_date
        ):
            raise QuizStorageError("GENERATION_PLAN_INVALID")
        if not session.scalar(
            select(QuizSlot.id).where(QuizSlot.generation_job_id == job.id).limit(1)
        ):
            return None
        if any(not use.available for use in generation_knowledge_uses(session, plan)):
            return None
        if _inspect(session, None, job, plan).action != "COMPLETE":
            return None
        item_ids, publication_plan = _check_drafts(session, None, plan, job_id=job.id)
        result = _store_completion(
            session, daily, job, item_ids, _now(session), empty_reason="GENERATION_EXHAUSTED"
        )
        if publication_plan is not None:
            _check_current_knowledge(session, publication_plan)
        _check_date(session, daily)
        return result


def finalize_generation(
    session: Session, claim: GenerationExecutionClaim, *, stop_reason=None
) -> GenerationFinalization:
    """진행 중인 호출이 없을 때만 마감합니다. 예산 보류는 같은 작업을 유지합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        result = _inspect(session, claim, job, plan)
        window = generation_window(plan)
        due = max(_now(session), job.next_run_at, result.next_run_at or job.next_run_at)
        if result.action == "IN_PROGRESS" or (
            stop_reason is None
            and result.action != "COMPLETE"
            and due + window <= daily.deadline_at
        ):
            raise QuizStorageError("GENERATION_NOT_COMPLETE")
        item_ids, publication_plan = _check_drafts(session, claim, plan)
        now, lease = _now(session), job.lease_expires_at
        if stop_reason == "BUDGET_UNAVAILABLE" and not item_ids:
            session.execute(
                update(QuizGenerationJob)
                .where(QuizGenerationJob.id == job.id)
                .values(status="BLOCKED_BY_BUDGET", execution_token=None, lease_expires_at=None)
            )
            session.execute(
                update(DailySession)
                .where(DailySession.id == daily.id)
                .values(generation_status="BLOCKED_BY_BUDGET")
            )
            _check_date(session, daily)
            if _now(session) >= lease:
                raise QuizStorageError("EXECUTION_REPLACED")
            return GenerationFinalization(job.id, daily.id, "BLOCKED_BY_BUDGET", (), None)
        completed = _store_completion(
            session,
            daily,
            job,
            item_ids,
            now,
            empty_reason=stop_reason
            or ("GENERATION_EXHAUSTED" if result.action == "COMPLETE" else "GENERATION_DEADLINE"),
        )
        # 쓰기 후에도 공개할 전체 근거와 날짜·기존 lease를 다시 검사합니다.
        if item_ids:
            _check_current_knowledge(session, publication_plan)
        _check_date(session, daily)
        if _now(session) >= lease:
            raise QuizStorageError("EXECUTION_REPLACED")
        return completed


def expire_generation(session: Session, job_id: UUID) -> GenerationFinalization:
    """전날 이전의 미공개 생성만 명시적으로 종료하고 원본과 시도 이력을 보존합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job = _lock_generation_context(session, job_id)
        if job.recovery_epoch != control.recovery_epoch or job.status == "BLOCKED_BY_RECOVERY":
            raise QuizStorageError("EXECUTION_REPLACED")
        if daily.published_at is not None or daily.status != "PLANNED":
            raise QuizStorageError("SESSION_CLOSED")
        if job.status not in {"QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_BUDGET"}:
            raise QuizStorageError("JOB_NOT_WRITABLE")
        if daily.generation_status != job.status:
            raise QuizStorageError("SESSION_STATE_CONFLICT")
        now = _now(session)
        if now < daily.deadline_at:
            raise QuizStorageError("GENERATION_NOT_EXPIRED")
        return _store_expiration(session, daily, job)


def _store_expiration(session, daily, job):
    """검증된 과거 미공개 작업의 마감입니다. 일반 만료와 복원 종료에서 재사용합니다."""
    session.execute(
        update(QuizGenerationJob)
        .where(QuizGenerationJob.id == job.id)
        .values(
            status="EXPIRED",
            recovery_previous_status=None,
            execution_token=None,
            lease_expires_at=None,
        )
    )
    session.execute(
        update(DailySession)
        .where(DailySession.id == daily.id)
        .values(
            status="ABANDONED",
            generation_status="EXPIRED",
            closed_at=daily.deadline_at,
            closed_reason="GENERATION_EXPIRED",
        )
    )
    return GenerationFinalization(job.id, daily.id, "EXPIRED", (), "GENERATION_EXPIRED")
