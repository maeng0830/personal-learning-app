"""생성 요청을 한 번 호출하고 결과와 비공개 초안을 함께 저장합니다."""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from personal_learning_app.knowledge_eligibility import claim_eligibility, lock_knowledge_state
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    KnowledgeClaim,
    KnowledgeClaimVersion,
)
from personal_learning_app.learning_llm import GenerationResult, LearningLlmError
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient
from personal_learning_app.learning_models import QuizItem, QuizSlot
from personal_learning_app.llm_execution import (
    execute_reserved,
    prepare_count,
    reserve_execution,
    resolve_count,
)
from personal_learning_app.openai_client import COUNT_TIMEOUT_SECONDS
from personal_learning_app.quiz_generation_execution import (
    GenerationExecutionClaim,
    renew_generation,
)
from personal_learning_app.quiz_generation_quality import filter_generation_quality
from personal_learning_app.quiz_generation_requests import (
    _boundary,
    _load_request,
    begin_generation_attempt,
    finish_generation_attempt,
    get_generation_attempt,
    register_generation_request,
)
from personal_learning_app.quiz_generation_requests import (
    _context as _request_context,
)
from personal_learning_app.quiz_item_storage import _check_claim_versions, store_generated_item
from personal_learning_app.quiz_storage import QuizStorageError, _now
from personal_learning_app.settings import Settings

SCRIPTED_CALL_TIMEOUT_SECONDS = 30
CALL_COMMIT_MARGIN_SECONDS = 15


def generation_window(plan):
    timeout = (
        plan.execution.policy.timeout_seconds + COUNT_TIMEOUT_SECONDS
        if plan.execution
        else SCRIPTED_CALL_TIMEOUT_SECONDS
    )
    return timedelta(seconds=timeout + CALL_COMMIT_MARGIN_SECONDS)


@dataclass(frozen=True)
class GenerationCallResult:
    attempt_id: UUID
    status: str
    item_ids: tuple[UUID, ...]
    failed_slot_nos: tuple[int, ...]
    error_code: str | None
    called: bool


def _context(session, claim):
    lock_knowledge_state(session)
    return _request_context(session, claim)


def _check_current_knowledge(session, request):
    for slot in request.slots:
        for fixed in slot.claims:
            identity = session.get(KnowledgeClaim, (fixed.vault_id, fixed.claim.claim_id))
            if identity is None or identity.owner_scope_key is None:
                raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")
            try:
                gate = claim_eligibility(
                    session,
                    scope_key=identity.owner_scope_key,
                    claim_id=identity.claim_id,
                    objective=slot.unit.objective,
                )
            except KnowledgeImportError:
                raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING") from None
            current = session.get(
                KnowledgeClaimVersion,
                (identity.current_import_id, identity.vault_id, identity.claim_id),
            )
            if (
                not gate["eligible"]
                or gate["claim_content_hash"] != fixed.claim.claim_content_hash
                or current is None
                or current.concept_id != slot.unit.concept_id
            ):
                raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")


def _summary(session, job_id, attempt, *, called):
    result = attempt.result or {"items": [], "failures": []}
    numbers = [item["slot_no"] for item in result["items"]]
    identifiers = tuple(
        session.scalars(
            select(QuizItem.id)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .where(QuizSlot.generation_job_id == job_id, QuizSlot.slot_no.in_(numbers))
            .order_by(QuizSlot.slot_no)
        )
    )
    return GenerationCallResult(
        attempt.id,
        attempt.status,
        identifiers,
        tuple(f["slot_no"] for f in result["failures"]),
        attempt.error_code,
        called,
    )


def _prepare(engine, claim, request_id, attempt_id, slot_nos):
    with Session(engine) as session, session.begin():
        control, daily, job, plan = _context(session, claim)
        if plan.execution is not None:
            raise QuizStorageError("SCRIPTED_EXECUTION_FORBIDDEN")
        request = register_generation_request(session, claim, request_id, slot_nos)
        _check_claim_versions(session, plan)
        _check_current_knowledge(session, request)
        window = timedelta(seconds=SCRIPTED_CALL_TIMEOUT_SECONDS + CALL_COMMIT_MARGIN_SECONDS)
        if get_generation_attempt(session, attempt_id) is None:
            if job.next_run_at > _now(session):
                raise QuizStorageError("GENERATION_RETRY_NOT_DUE")
            if job.lease_expires_at - _now(session) < window:
                renew_generation(session, claim)
            if job.lease_expires_at - _now(session) < window:
                raise QuizStorageError("GENERATION_CALL_WINDOW_TOO_SHORT")
        prepared = begin_generation_attempt(session, claim, request_id, attempt_id)
        _check_current_knowledge(session, request)
        duplicate = None
        if not prepared.created:
            duplicate = _summary(
                session, job.id, get_generation_attempt(session, attempt_id), called=False
            )
        _boundary(session, control, daily, job, claim)
        if prepared.created and job.lease_expires_at - _now(session) < window:
            raise QuizStorageError("GENERATION_CALL_WINDOW_TOO_SHORT")
    # context를 벗어난 뒤에만 ticket을 반환합니다. commit 실패 시 호출하지 않습니다.
    return prepared, duplicate


def _finish(engine, claim, attempt_id, value):
    with Session(engine) as session, session.begin():
        control, daily, job, plan = _context(session, claim)
        current = get_generation_attempt(session, attempt_id)
        if (
            current is not None
            and current.status == "STARTED"
            and isinstance(value, GenerationResult)
        ):
            request = _load_request(session, job.id, plan, current.request_id)
            value = filter_generation_quality(session, job.id, request, value, _now(session))
        attempt = finish_generation_attempt(session, claim, attempt_id, value)
        if attempt.result is not None:
            request = _load_request(session, job.id, plan, attempt.request_id)
            _check_claim_versions(session, plan)
            _check_current_knowledge(session, request)
            for item in attempt.result["items"]:
                store_generated_item(
                    session,
                    claim.job_id,
                    item["slot_no"],
                    item,
                    execution_token=claim.execution_token,
                    recovery_epoch=claim.recovery_epoch,
                )
            _check_current_knowledge(session, request)
        result = _summary(session, claim.job_id, attempt, called=True)
        _boundary(session, control, daily, job, claim)
    return result


def check_scripted_permission(settings, learning_llm, budget_allowed):
    if settings.app_env not in {"development", "test"}:
        raise QuizStorageError("SCRIPTED_EXECUTION_FORBIDDEN")
    if learning_llm is None:
        raise QuizStorageError("NOT_CONFIGURED")
    if type(learning_llm) is not ScriptedLearningLlmClient:
        raise QuizStorageError("SCRIPTED_CLIENT_REQUIRED")
    if type(budget_allowed) is not bool:
        raise QuizStorageError("GENERATION_PERMISSION_INVALID")
    if not budget_allowed:
        raise QuizStorageError("BUDGET_UNAVAILABLE")


async def generate_scripted_drafts(
    engine: Engine,
    claim: GenerationExecutionClaim,
    request_id: UUID,
    attempt_id: UUID,
    slot_nos: tuple[int, ...],
    *,
    settings: Settings,
    learning_llm: ScriptedLearningLlmClient | None,
    budget_allowed: bool,
) -> GenerationCallResult:
    """명시적 개발/테스트 허가로 한 번 실행합니다. 자동 재시도나 공개는 없습니다."""
    check_scripted_permission(settings, learning_llm, budget_allowed)
    prepared, duplicate = await asyncio.to_thread(
        _prepare, engine, claim, request_id, attempt_id, slot_nos
    )
    if duplicate is not None:
        return duplicate
    try:
        async with asyncio.timeout(SCRIPTED_CALL_TIMEOUT_SECONDS):
            value = await learning_llm.generate_quiz(prepared.request)
    except TimeoutError:
        value = LearningLlmError("TIMEOUT")
    except LearningLlmError as error:
        value = error
    return await asyncio.to_thread(_finish, engine, claim, attempt_id, value)


def _prepare_openai(engine, claim, request_id, attempt_id, count=None):
    with Session(engine) as session, session.begin():
        control, daily, job, plan = _context(session, claim)
        if plan.execution is None:
            raise QuizStorageError("NOT_CONFIGURED")
        request = _load_request(session, job.id, plan, request_id)
        _check_claim_versions(session, plan)
        _check_current_knowledge(session, request)
        if job.next_run_at > _now(session):
            raise QuizStorageError("GENERATION_RETRY_NOT_DUE")
        if count is None:
            window = generation_window(plan)
            if daily.deadline_at - _now(session) < window:
                raise QuizStorageError("GENERATION_CALL_WINDOW_TOO_SHORT")
            renew_generation(session, claim, duration=window + timedelta(seconds=30))
            prepared = prepare_count(session, control, plan.execution, request)
        else:
            window = timedelta(
                seconds=plan.execution.policy.timeout_seconds + CALL_COMMIT_MARGIN_SECONDS
            )
            ticket = begin_generation_attempt(session, claim, request_id, attempt_id)
            if not ticket.created:
                raise QuizStorageError("RESERVATION_CONFLICT")
            prepared = reserve_execution(session, plan.execution, attempt_id, count)
        _check_current_knowledge(session, request)
        _boundary(session, control, daily, job, claim)
        if job.lease_expires_at - _now(session) < window:
            raise QuizStorageError("GENERATION_CALL_WINDOW_TOO_SHORT")
        return request, prepared


async def generate_openai_drafts(engine, claim, request_id):
    attempt_id = uuid4()
    args = engine, claim, request_id, attempt_id
    try:
        _, prepared = await asyncio.to_thread(_prepare_openai, *args)
        count = await resolve_count(engine, request_id, prepared)
        request, call = await asyncio.to_thread(_prepare_openai, *args, count)
    except LearningLlmError:
        raise QuizStorageError("INPUT_COUNT_FAILED") from None
    value = await execute_reserved(engine, attempt_id, call, request)
    return await asyncio.to_thread(_finish, engine, claim, attempt_id, value)
