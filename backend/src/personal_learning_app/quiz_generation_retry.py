"""원장으로 다음 생성 요청을 판정하고 같은 작업에 재시도 시각을 예약합니다."""

import random
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import (
    GenerationRequestSlot,
    QuizGenerationJob,
    QuizItem,
    QuizSlot,
)
from personal_learning_app.quiz_generation_execution import (
    GenerationExecutionClaim,
    release_generation,
)
from personal_learning_app.quiz_generation_requests import (
    RETRYABLE_ERRORS,
    _boundary,
    _last_attempt,
    _load_request,
    _result,
    get_generation_request,
    register_generation_request,
)
from personal_learning_app.quiz_generation_service import (
    CALL_COMMIT_MARGIN_SECONDS,
    SCRIPTED_CALL_TIMEOUT_SECONDS,
    _check_current_knowledge,
    _context,
)
from personal_learning_app.quiz_item_storage import (
    _check_claim_versions,
    _check_date,
    get_generation_slots,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now


@dataclass(frozen=True)
class GenerationContinuation:
    action: Literal["CALL", "NEW_REQUEST", "IN_PROGRESS", "COMPLETE", "DEADLINE", "RETRY_WAIT"]
    request_id: UUID | None
    slot_nos: tuple[int, ...]
    next_run_at: datetime | None
    excluded_slot_nos: tuple[int, ...]


def _inspect(session, claim, job, plan):
    slots = get_generation_slots(session, job.id)
    selected = {s.slot_no: s for s in plan.slots}
    if len(slots) != len(selected):
        raise QuizStorageError("SLOT_NOT_FOUND")
    _check_claim_versions(session, plan)
    items = {
        item.slot_id: item
        for item in session.scalars(
            select(QuizItem)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .where(QuizSlot.generation_job_id == job.id)
            .execution_options(populate_existing=True)
        )
    }
    closed, new_slots, active = [], [], []
    requests, candidates = {}, {}
    for slot in slots:
        if slot.slot_no not in selected or slot.input_snapshot != selected[slot.slot_no].model_dump(
            mode="json"
        ):
            raise QuizStorageError("SLOT_PLAN_MISMATCH")
        if slot.status == "VALIDATED":
            if slot.id not in items:
                raise QuizStorageError("GENERATION_DRAFT_PENDING")
            continue
        if slot.status == "EXCLUDED":
            closed.append(slot.slot_no)
            continue
        if slot.id in items:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        link = session.scalar(
            select(GenerationRequestSlot)
            .where(GenerationRequestSlot.slot_id == slot.id)
            .order_by(GenerationRequestSlot.quality_round.desc())
            .limit(1)
        )
        if link is None:
            new_slots.append(slot.slot_no)
            continue
        if link.request_id not in requests:
            request = _load_request(session, job.id, plan, link.request_id)
            last = _last_attempt(session, link.request_id)
            requests[link.request_id] = request, last
        request, last = requests[link.request_id]
        numbers = tuple(s.slot_no for s in request.slots)
        if last is None:
            due = get_generation_request(session, request.request_id).created_at
            candidates[request.request_id] = True, due, numbers
        elif last.status == "STARTED" and last.execution_token == claim.execution_token:
            active.append((request.request_id, numbers))
        elif last.status == "RESPONDED":
            result = _result(request, last.result)
            if slot.slot_no not in {f["slot_no"] for f in result["failures"]}:
                raise QuizStorageError("GENERATION_DRAFT_PENDING")
            if link.quality_round == 3:
                closed.append(slot.slot_no)
            else:
                new_slots.append(slot.slot_no)
        elif last.attempt_no == 3 or (
            last.status == "FAILED" and last.error_code not in RETRYABLE_ERRORS
        ):
            closed.append(slot.slot_no)
        else:
            if last.status == "FAILED":
                due = last.retry_not_before
                if due is None:
                    raise QuizStorageError("GENERATION_RETRY_INVALID")
            else:
                due = last.started_at + timedelta(seconds=2**last.attempt_no)
            candidates[request.request_id] = False, due, numbers
    excluded = tuple(sorted(closed))
    if active:
        identifier, numbers = min(active, key=lambda v: (min(v[1]), v[0]))
        return GenerationContinuation("IN_PROGRESS", identifier, numbers, None, excluded)
    unstarted = {k: v for k, v in candidates.items() if v[0]}
    if unstarted:
        identifier = min(unstarted, key=lambda k: (min(unstarted[k][2]), k))
    elif new_slots:
        return GenerationContinuation(
            "NEW_REQUEST", None, tuple(sorted(new_slots)[:4]), None, excluded
        )
    elif candidates:
        identifier = min(candidates, key=lambda k: (candidates[k][1], min(candidates[k][2]), k))
    else:
        return GenerationContinuation("COMPLETE", None, (), None, excluded)
    _, due, numbers = candidates[identifier]
    if any(s.status not in {"PENDING", "GENERATING"} for s in slots if s.slot_no in numbers):
        raise QuizStorageError("SLOT_PLAN_MISMATCH")
    return GenerationContinuation("CALL", identifier, numbers, max(due, job.next_run_at), excluded)


def inspect_generation_continuation(
    session: Session, claim: GenerationExecutionClaim
) -> GenerationContinuation:
    """현재 점유자가 원장을 읽습니다. 등록·예약이나 호출 허가는 하지 않습니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        result = _inspect(session, claim, job, plan)
        _boundary(session, control, daily, job, claim)
        return result


def schedule_generation_continuation(
    session: Session, claim: GenerationExecutionClaim
) -> GenerationContinuation:
    """다음 요청·시각을 저장하고 같은 작업을 반납합니다. 오류 시 전체 rollback합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        result = _inspect(session, claim, job, plan)
        if result.action == "IN_PROGRESS":
            return result
        now = _now(session)
        due = max(now, job.next_run_at, result.next_run_at or now)
        if result.action == "CALL":
            last = _last_attempt(session, result.request_id)
            if last is not None:
                base = last.finished_at if last.status == "FAILED" else last.started_at
                due = max(due, base + timedelta(seconds=2**last.attempt_no + random.uniform(0, 1)))
        window = timedelta(seconds=SCRIPTED_CALL_TIMEOUT_SECONDS + CALL_COMMIT_MARGIN_SECONDS)
        if result.action != "COMPLETE" and due + window > daily.deadline_at:
            return replace(result, action="DEADLINE", next_run_at=None)
        if result.excluded_slot_nos:
            session.execute(
                update(QuizSlot)
                .where(
                    QuizSlot.generation_job_id == job.id,
                    QuizSlot.slot_no.in_(result.excluded_slot_nos),
                    QuizSlot.status.in_(("PENDING", "GENERATING")),
                )
                .values(status="EXCLUDED")
            )
        if result.action == "COMPLETE":
            _boundary(session, control, daily, job, claim)
            return result
        identifier = result.request_id
        if result.action == "NEW_REQUEST":
            identifier = uuid4()
            request = register_generation_request(session, claim, identifier, result.slot_nos)
        else:
            request = _load_request(session, job.id, plan, identifier)
        _check_current_knowledge(session, request)
        _boundary(session, control, daily, job, claim)
        deadline = job.lease_expires_at
        session.execute(
            update(QuizGenerationJob).where(QuizGenerationJob.id == job.id).values(next_run_at=due)
        )
        release_generation(session, claim)
        _check_current_knowledge(session, request)
        _check_date(session, daily)
        final_now = _now(session)
        if final_now >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
        if max(due, final_now) + window > daily.deadline_at:
            raise QuizStorageError("GENERATION_CALL_WINDOW_TOO_SHORT")
        return replace(result, action="RETRY_WAIT", request_id=identifier, next_run_at=due)
