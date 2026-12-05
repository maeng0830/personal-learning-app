"""고정 생성 요청·품질 회차와 시작한 통신 시도를 저장합니다. 호출 허가는 별도입니다."""

import json
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_llm import (
    GenerationResult,
    LearningLlmError,
    QuizGenerationRequest,
    SlotFailure,
    validate_slot_item,
)
from personal_learning_app.learning_models import (
    GenerationAttempt,
    GenerationRequest,
    GenerationRequestSlot,
    QuizItem,
    QuizSlot,
)
from personal_learning_app.quiz_generation_execution import GenerationExecutionClaim
from personal_learning_app.quiz_item_storage import (
    _check_claim_versions,
    _check_date,
    _check_execution,
    _lock_generation,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now, _require_flushed_quiz_state

RETRYABLE_ERRORS = frozenset({"TIMEOUT", "TRANSIENT_ERROR", "RATE_LIMITED"})
PERMANENT_ERRORS = frozenset(
    {"NOT_CONFIGURED", "PERMANENT_ERROR", "SCRIPT_EXHAUSTED", "UNEXPECTED_REQUEST"}
)


@dataclass(frozen=True)
class PreparedGenerationAttempt:
    attempt_id: UUID
    attempt_no: int
    request: QuizGenerationRequest = field(repr=False)
    created: bool


def get_generation_request(session: Session, request_id: UUID) -> GenerationRequest | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(GenerationRequest)
            .where(GenerationRequest.id == request_id)
            .execution_options(populate_existing=True)
        )


def get_generation_attempt(session: Session, attempt_id: UUID) -> GenerationAttempt | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(GenerationAttempt)
            .where(GenerationAttempt.id == attempt_id)
            .execution_options(populate_existing=True)
        )


def _context(session, claim):
    control, daily, job, plan = _lock_generation(session, claim.job_id)
    _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)
    if daily.generation_status != "RUNNING":
        raise QuizStorageError("SESSION_STATE_CONFLICT")
    return control, daily, job, plan


def _boundary(session, control, daily, job, claim):
    _check_date(session, daily)
    _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)


def _last_attempt(session, request_id):
    return session.scalar(
        select(GenerationAttempt)
        .where(GenerationAttempt.request_id == request_id)
        .order_by(GenerationAttempt.attempt_no.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )


def _request_hash(request):
    return sha256(
        json.dumps(
            request.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _result(request, value):
    try:
        if isinstance(value, GenerationResult):
            value = json.loads(value.model_dump_json(warnings="error"))
        result = GenerationResult.model_validate_json(json.dumps(value))
        selected = {s.slot_no: s for s in request.slots}
        covered = [i.slot_no for i in result.items] + [f.slot_no for f in result.failures]
        if len(covered) != len(set(covered)) or set(covered) != selected.keys():
            raise ValueError
        for item in result.items:
            validate_slot_item(selected[item.slot_no], item)
        return result.model_dump(mode="json")
    except ValueError, TypeError, KeyError:
        raise QuizStorageError("GENERATION_RESULT_INVALID") from None


def _load_request(session, job_id, plan, request_id):
    row = get_generation_request(session, request_id)
    if row is None:
        raise QuizStorageError("GENERATION_REQUEST_NOT_FOUND")
    if row.job_id != job_id:
        raise QuizStorageError("GENERATION_REQUEST_CONFLICT")
    try:
        request = QuizGenerationRequest.model_validate_json(json.dumps(row.input_snapshot))
        selected = {s.slot_no: s for s in plan.slots}
        if (
            request.request_id != row.id
            or row.input_hash != _request_hash(request)
            or request.prompt_version != plan.prompt_version
            or any(selected.get(s.slot_no) != s for s in request.slots)
        ):
            raise ValueError
        links = session.execute(
            select(GenerationRequestSlot, QuizSlot)
            .join(QuizSlot, QuizSlot.id == GenerationRequestSlot.slot_id)
            .where(GenerationRequestSlot.request_id == request_id)
        ).all()
        if (
            len(links) != len(request.slots)
            or {s.slot_no for _, s in links} != {s.slot_no for s in request.slots}
            or any(
                slot.generation_job_id != job_id
                or slot.input_snapshot != selected[slot.slot_no].model_dump(mode="json")
                for _, slot in links
            )
        ):
            raise ValueError
    except ValueError, TypeError, KeyError:
        raise QuizStorageError("GENERATION_REQUEST_INVALID") from None
    return request


def register_generation_request(
    session: Session, claim: GenerationExecutionClaim, request_id: UUID, slot_nos: tuple[int, ...]
) -> QuizGenerationRequest:
    require_transaction(session)
    if (
        not isinstance(request_id, UUID)
        or type(slot_nos) is not tuple
        or not 1 <= len(slot_nos) <= 4
        or any(type(n) is not int or n <= 0 for n in slot_nos)
        or len(set(slot_nos)) != len(slot_nos)
    ):
        raise QuizStorageError("GENERATION_REQUEST_INVALID")
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        selected = {s.slot_no: s for s in plan.slots}
        if set(slot_nos) - selected.keys():
            raise QuizStorageError("SLOT_NOT_FOUND")
        request = QuizGenerationRequest(
            schema_version=1,
            purpose="QUIZ_GENERATION",
            request_id=request_id,
            prompt_version=plan.prompt_version,
            slots=tuple(selected[n] for n in sorted(slot_nos)),
        )
        existing = get_generation_request(session, request_id)
        if existing is not None:
            saved = _load_request(session, job.id, plan, request_id)
            if saved != request:
                raise QuizStorageError("GENERATION_REQUEST_CONFLICT")
            return saved
        _check_claim_versions(session, plan)
        slots = session.scalars(
            select(QuizSlot)
            .where(QuizSlot.generation_job_id == job.id, QuizSlot.slot_no.in_(slot_nos))
            .order_by(QuizSlot.slot_no)
            .with_for_update()
        ).all()
        if len(slots) != len(slot_nos):
            raise QuizStorageError("SLOT_NOT_FOUND")
        rounds = []
        for slot in slots:
            if slot.input_snapshot != selected[slot.slot_no].model_dump(mode="json"):
                raise QuizStorageError("SLOT_PLAN_MISMATCH")
            if (
                slot.status not in {"PENDING", "GENERATING"}
                or session.scalar(select(QuizItem.id).where(QuizItem.slot_id == slot.id))
                is not None
            ):
                raise QuizStorageError("SLOT_CLOSED")
            previous = session.scalar(
                select(GenerationRequestSlot)
                .where(GenerationRequestSlot.slot_id == slot.id)
                .order_by(GenerationRequestSlot.quality_round.desc())
                .limit(1)
            )
            number = 1
            if previous is not None:
                old_request = _load_request(session, job.id, plan, previous.request_id)
                last = _last_attempt(session, previous.request_id)
                if last is None or last.status != "RESPONDED":
                    raise QuizStorageError("QUALITY_RETRY_NOT_ALLOWED")
                result = _result(old_request, last.result)
                if slot.slot_no not in {f["slot_no"] for f in result["failures"]}:
                    raise QuizStorageError("SLOT_CLOSED")
                number = previous.quality_round + 1
            if number > 3:
                raise QuizStorageError("QUALITY_ATTEMPTS_EXHAUSTED")
            rounds.append(dict(request_id=request_id, slot_id=slot.id, quality_round=number))
        session.execute(
            insert(GenerationRequest).values(
                id=request_id,
                job_id=job.id,
                input_snapshot=request.model_dump(mode="json"),
                input_hash=_request_hash(request),
            )
        )
        session.execute(insert(GenerationRequestSlot), rounds)
        _boundary(session, control, daily, job, claim)
        return request


def begin_generation_attempt(
    session: Session, claim: GenerationExecutionClaim, request_id: UUID, attempt_id: UUID
) -> PreparedGenerationAttempt:
    require_transaction(session)
    if not isinstance(attempt_id, UUID):
        raise QuizStorageError("GENERATION_ATTEMPT_INVALID")
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        request = _load_request(session, job.id, plan, request_id)
        existing = get_generation_attempt(session, attempt_id)
        if existing is not None:
            if (
                existing.request_id != request_id
                or existing.execution_token != claim.execution_token
                or existing.recovery_epoch != claim.recovery_epoch
            ):
                raise QuizStorageError("GENERATION_ATTEMPT_CONFLICT")
            return PreparedGenerationAttempt(existing.id, existing.attempt_no, request, False)
        links = session.execute(
            select(GenerationRequestSlot, QuizSlot)
            .join(QuizSlot, QuizSlot.id == GenerationRequestSlot.slot_id)
            .where(GenerationRequestSlot.request_id == request_id)
        ).all()
        for link, slot in links:
            latest = session.scalar(
                select(GenerationRequestSlot.quality_round)
                .where(GenerationRequestSlot.slot_id == slot.id)
                .order_by(GenerationRequestSlot.quality_round.desc())
                .limit(1)
            )
            if latest != link.quality_round or slot.status not in {"PENDING", "GENERATING"}:
                raise QuizStorageError("SLOT_CLOSED")
        last = _last_attempt(session, request_id)
        now = _now(session)
        if last is not None:
            if last.status == "RESPONDED":
                raise QuizStorageError("GENERATION_REQUEST_FINISHED")
            if last.status == "STARTED" and last.execution_token == claim.execution_token:
                raise QuizStorageError("GENERATION_ATTEMPT_IN_PROGRESS")
            if last.attempt_no == 3:
                raise QuizStorageError("COMMUNICATION_ATTEMPTS_EXHAUSTED")
            if last.status == "FAILED":
                if last.error_code not in RETRYABLE_ERRORS:
                    raise QuizStorageError("GENERATION_REQUEST_FINISHED")
                if last.retry_not_before is None or now < last.retry_not_before:
                    raise QuizStorageError("GENERATION_RETRY_NOT_DUE")
        number = last.attempt_no + 1 if last else 1
        session.execute(
            insert(GenerationAttempt).values(
                id=attempt_id,
                request_id=request_id,
                attempt_no=number,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
                started_at=now,
            )
        )
        session.execute(
            update(QuizSlot)
            .where(QuizSlot.id.in_([slot.id for _, slot in links]))
            .values(status="GENERATING")
        )
        _boundary(session, control, daily, job, claim)
        return PreparedGenerationAttempt(attempt_id, number, request, True)


def finish_generation_attempt(
    session: Session,
    claim: GenerationExecutionClaim,
    attempt_id: UUID,
    value: GenerationResult | LearningLlmError,
) -> GenerationAttempt:
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        attempt = session.scalar(
            select(GenerationAttempt)
            .where(GenerationAttempt.id == attempt_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if attempt is None:
            raise QuizStorageError("GENERATION_ATTEMPT_NOT_FOUND")
        if (
            attempt.execution_token != claim.execution_token
            or attempt.recovery_epoch != claim.recovery_epoch
        ):
            raise QuizStorageError("EXECUTION_REPLACED")
        request = _load_request(session, job.id, plan, attempt.request_id)
        result, error, retry = None, None, None
        if isinstance(value, LearningLlmError):
            try:
                error = LearningLlmError(value.code, retry_after_seconds=value.retry_after_seconds)
            except ValueError:
                raise QuizStorageError("GENERATION_RESULT_INVALID") from None
            if error.code in {"INVALID_OUTPUT", "OUTPUT_TOO_LARGE"}:
                value = GenerationResult(
                    items=(),
                    failures=tuple(
                        SlotFailure(slot_no=s.slot_no, code="INVALID_ITEM") for s in request.slots
                    ),
                    usage=None,
                )
                error = None
            elif error.code not in RETRYABLE_ERRORS | PERMANENT_ERRORS:
                raise QuizStorageError("GENERATION_RESULT_INVALID")
        if error is None:
            result = _result(request, value)
        elif error.code in RETRYABLE_ERRORS and attempt.attempt_no < 3:
            retry = max(2**attempt.attempt_no, error.retry_after_seconds or 0)
        status = "RESPONDED" if result is not None else "FAILED"
        code = error.code if error else None
        retry_after = error.retry_after_seconds if error else None
        if attempt.status != "STARTED":
            if (
                attempt.status != status
                or attempt.result != result
                or attempt.error_code != code
                or attempt.retry_after_seconds != retry_after
            ):
                raise QuizStorageError("GENERATION_ATTEMPT_CONFLICT")
            return attempt
        now = _now(session)
        session.execute(
            update(GenerationAttempt)
            .where(GenerationAttempt.id == attempt.id)
            .values(
                status=status,
                result=result,
                error_code=code,
                finished_at=now,
                retry_not_before=now + timedelta(seconds=retry) if retry is not None else None,
                retry_after_seconds=retry_after,
            )
        )
        _boundary(session, control, daily, job, claim)
        return attempt
