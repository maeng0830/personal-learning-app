"""수락된 답변의 고정 입력으로 채점하고 시도·결과를 영속화합니다."""

import asyncio
import random
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning_llm import (
    GradingResult,
    LearningLlmError,
    request_hash,
    validate_grading_result,
)
from personal_learning_app.learning_models import GradingAttempt, GradingJob
from personal_learning_app.llm_execution import (
    execute_reserved,
    prepare_count,
    reserve_execution,
    resolve_count,
)
from personal_learning_app.openai_client import COUNT_TIMEOUT_SECONDS
from personal_learning_app.quiz_generation_requests import RETRYABLE_ERRORS
from personal_learning_app.quiz_generation_service import (
    CALL_COMMIT_MARGIN_SECONDS,
    SCRIPTED_CALL_TIMEOUT_SECONDS,
    check_scripted_permission,
)
from personal_learning_app.quiz_item_storage import _check_execution
from personal_learning_app.quiz_knowledge import item_knowledge_use
from personal_learning_app.quiz_outcome_storage import (
    _job_plan,
    _lock_context,
    get_grading_outcome,
    store_subjective_outcome,
    store_ungraded_outcome,
)
from personal_learning_app.quiz_progress import refresh_response_progress
from personal_learning_app.quiz_storage import QuizStorageError, _now

GRADING_LEASE = timedelta(seconds=60)


@dataclass(frozen=True)
class GradingExecutionClaim:
    job_id: UUID
    execution_token: UUID = field(repr=False)
    recovery_epoch: UUID | None


def _context(session, job_id, *, claim=None, knowledge=True):
    require_transaction(session)
    if knowledge:
        lock_knowledge_state(session)
    response_id = session.scalar(select(GradingJob.response_id).where(GradingJob.id == job_id))
    if response_id is None:
        raise QuizStorageError("JOB_NOT_FOUND")
    control, job, item, response = _lock_context(session, response_id)
    if control.recovery_required or job.status == "BLOCKED_BY_RECOVERY":
        raise QuizStorageError("RECOVERY_REQUIRED")
    if job.recovery_epoch != control.recovery_epoch:
        raise QuizStorageError("EXECUTION_REPLACED")
    plan = _job_plan(job, response)
    if claim is not None:
        _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)
        if item.invalidated_at is not None:
            raise QuizStorageError("ITEM_INVALIDATED")
        # 수락 당시 입력을 유지합니다. 일시 차단/만료는 채점을 취소하지 않습니다.
        if knowledge and item_knowledge_use(session, item.id).permanent_reason:
            raise QuizStorageError("ITEM_INVALIDATED")
    return control, job, item, response, plan


def claim_grading(session: Session, job_id: UUID) -> GradingExecutionClaim | None:
    with session.no_autoflush:
        control, job, item, response, _ = _context(session, job_id, knowledge=False)
        if job.status not in {"QUEUED", "RUNNING", "RETRY_WAIT"} or item.invalidated_at is not None:
            return None
        if get_grading_outcome(session, response.id) is not None:
            return None
        now = _now(session)
        if (job.status == "RUNNING" and job.lease_expires_at > now) or (
            job.status != "RUNNING" and job.next_run_at > now
        ):
            return None
        claim = GradingExecutionClaim(job.id, uuid4(), control.recovery_epoch)
        session.execute(
            update(GradingJob)
            .where(GradingJob.id == job.id)
            .values(
                status="RUNNING",
                execution_token=claim.execution_token,
                lease_expires_at=now + GRADING_LEASE,
            )
        )
        return claim


def _last_attempt(session, job, plan):
    row = session.scalar(
        select(GradingAttempt)
        .where(GradingAttempt.job_id == job.id)
        .order_by(GradingAttempt.attempt_no.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if row is not None and (
        row.request_id != plan.request.request_id or row.input_hash != request_hash(plan.request)
    ):
        raise QuizStorageError("GRADING_PLAN_INVALID")
    return row


def defer_grading(session: Session, claim: GradingExecutionClaim) -> None:
    with session.no_autoflush:
        control, job, _, _, _ = _context(session, claim.job_id, claim=claim, knowledge=False)
        now, deadline = _now(session), job.lease_expires_at
        session.execute(
            update(GradingJob)
            .where(GradingJob.id == job.id)
            .values(
                status="RETRY_WAIT",
                next_run_at=max(job.next_run_at, now + timedelta(seconds=5)),
                execution_token=None,
                lease_expires_at=None,
            )
        )
        if _now(session) >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")


def _permission_failure(settings, client, allowed):
    try:
        check_scripted_permission(settings, client, allowed)
    except QuizStorageError as error:
        return "BUDGET_UNAVAILABLE" if error.code == "BUDGET_UNAVAILABLE" else "NOT_CONFIGURED"
    return None


def _prepare(engine, claim, attempt_id, settings, client, allowed, count=None):
    with Session(engine) as session, session.begin(), session.no_autoflush:
        control, job, _, response, plan = _context(session, claim.job_id, claim=claim)
        deadline = job.lease_expires_at
        last = _last_attempt(session, job, plan)
        if last is not None:
            if last.status == "RESPONDED" or (
                last.status == "FAILED" and last.error_code not in RETRYABLE_ERRORS
            ):
                raise QuizStorageError("GRADING_RESULT_MISSING")
            if last.status == "STARTED" and last.execution_token == claim.execution_token:
                raise QuizStorageError("GRADING_ATTEMPT_IN_PROGRESS")
            if last.attempt_no == 3:
                store_ungraded_outcome(
                    session,
                    response.id,
                    "ATTEMPTS_EXHAUSTED",
                    execution_token=claim.execution_token,
                    recovery_epoch=claim.recovery_epoch,
                )
                _refresh_progress(session, response.id, deadline)
                return None
            due = (
                last.retry_not_before
                if last.status == "FAILED"
                else last.started_at + timedelta(seconds=2**last.attempt_no)
            )
            if due is None or _now(session) < due:
                raise QuizStorageError("GRADING_RETRY_NOT_DUE")
        if plan.execution and count is None:
            prepared = prepare_count(session, control, plan.execution, plan.request)
            _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)
            if deadline - _now(session) < timedelta(
                seconds=COUNT_TIMEOUT_SECONDS + CALL_COMMIT_MARGIN_SECONDS
            ):
                raise QuizStorageError("GRADING_CALL_WINDOW_TOO_SHORT")
            return plan.request, prepared
        reason = "NOT_CONFIGURED" if plan.execution_backend == "UNCONFIGURED" else None
        if plan.execution_backend == "SCRIPTED":
            reason = _permission_failure(settings, client, allowed)
        if reason:
            store_ungraded_outcome(
                session,
                response.id,
                reason,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
            )
            _refresh_progress(session, response.id, deadline)
            return None
        now = _now(session)
        if now >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
        timeout = (
            plan.execution.policy.timeout_seconds
            if plan.execution
            else SCRIPTED_CALL_TIMEOUT_SECONDS
        )
        window = timedelta(seconds=timeout + CALL_COMMIT_MARGIN_SECONDS)
        if job.lease_expires_at - now < window:
            session.execute(
                update(GradingJob)
                .where(GradingJob.id == job.id)
                .values(lease_expires_at=now + max(GRADING_LEASE, window + timedelta(seconds=30)))
            )
        deadline = job.lease_expires_at
        number = last.attempt_no + 1 if last else 1
        session.execute(
            insert(GradingAttempt).values(
                id=attempt_id,
                job_id=job.id,
                request_id=plan.request.request_id,
                input_hash=request_hash(plan.request),
                attempt_no=number,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
                started_at=now,
            )
        )
        call = (
            reserve_execution(session, plan.execution, attempt_id, count)
            if plan.execution
            else None
        )
        _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)
        if deadline - _now(session) < window:
            raise QuizStorageError("GRADING_CALL_WINDOW_TOO_SHORT")
        return plan.request, call


def _refresh_progress(session, response_id, deadline):
    refresh_response_progress(session, response_id, _now(session))
    if _now(session) >= deadline:
        raise QuizStorageError("EXECUTION_REPLACED")


def _finish(engine, claim, attempt_id, value):
    with Session(engine) as session, session.begin(), session.no_autoflush:
        control, job, _, response, plan = _context(session, claim.job_id, claim=claim)
        deadline = job.lease_expires_at
        attempt = _last_attempt(session, job, plan)
        if (
            attempt is None
            or attempt.id != attempt_id
            or attempt.execution_token != claim.execution_token
            or attempt.status != "STARTED"
        ):
            raise QuizStorageError("GRADING_ATTEMPT_CONFLICT")
        now = _now(session)
        if isinstance(value, GradingResult):
            value = validate_grading_result(plan.request, value)
            session.execute(
                update(GradingAttempt)
                .where(GradingAttempt.id == attempt.id)
                .values(
                    status="RESPONDED",
                    finished_at=now,
                    result=value.model_dump(mode="json"),
                )
            )
            store_subjective_outcome(
                session,
                response.id,
                value,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
            )
            _refresh_progress(session, response.id, deadline)
            return
        if not isinstance(value, LearningLlmError):
            raise QuizStorageError("INVALID_GRADING_RESULT")
        retry = value.code in RETRYABLE_ERRORS and attempt.attempt_no < 3
        delay = max(2**attempt.attempt_no + random.uniform(0, 1), value.retry_after_seconds or 0)
        due = now + timedelta(seconds=delay) if retry else None
        session.execute(
            update(GradingAttempt)
            .where(GradingAttempt.id == attempt.id)
            .values(
                status="FAILED",
                finished_at=now,
                error_code=value.code,
                retry_not_before=due,
                retry_after_seconds=value.retry_after_seconds,
            )
        )
        if retry:
            deadline = job.lease_expires_at
            session.execute(
                update(GradingJob)
                .where(GradingJob.id == job.id)
                .values(
                    status="RETRY_WAIT",
                    next_run_at=due,
                    execution_token=None,
                    lease_expires_at=None,
                )
            )
            if _now(session) >= deadline:
                raise QuizStorageError("EXECUTION_REPLACED")
        else:
            reason = (
                "ATTEMPTS_EXHAUSTED"
                if value.code in RETRYABLE_ERRORS
                else "INVALID_OUTPUT"
                if value.code in {"INVALID_OUTPUT", "OUTPUT_TOO_LARGE"}
                else value.code
                if value.code in {"NOT_CONFIGURED", "BUDGET_UNAVAILABLE"}
                else "PERMANENT_ERROR"
            )
            store_ungraded_outcome(
                session,
                response.id,
                reason,
                execution_token=claim.execution_token,
                recovery_epoch=claim.recovery_epoch,
            )
            _refresh_progress(session, response.id, deadline)


def _ungraded(engine, claim, reason):
    with Session(engine) as session, session.begin():
        _, job, _, response, _ = _context(session, claim.job_id, claim=claim)
        deadline = job.lease_expires_at
        store_ungraded_outcome(
            session,
            response.id,
            reason,
            execution_token=claim.execution_token,
            recovery_epoch=claim.recovery_epoch,
        )
        _refresh_progress(session, response.id, deadline)


async def grade_response(engine, claim, *, settings, learning_llm, budget_allowed):
    """시도 commit 뒤 연결을 반환하고 한 번 호출합니다. 다음 호출은 DB 예약을 따릅니다."""
    attempt_id = uuid4()
    args = engine, claim, attempt_id, settings, learning_llm, budget_allowed
    try:
        prepared = await asyncio.to_thread(_prepare, *args)
        if prepared is None:
            return
        request, pending = prepared
        if pending is not None:
            count = await resolve_count(engine, request.request_id, pending)
            request, call = await asyncio.to_thread(_prepare, *args, count)
    except LearningLlmError:
        await asyncio.to_thread(_ungraded, engine, claim, "INPUT_COUNT_FAILED")
        return
    except QuizStorageError as error:
        if error.code not in {"NOT_CONFIGURED", "BUDGET_UNAVAILABLE"}:
            raise
        await asyncio.to_thread(_ungraded, engine, claim, error.code)
        return
    if pending is not None:
        value = await execute_reserved(engine, attempt_id, call, request)
        await asyncio.to_thread(_finish, engine, claim, attempt_id, value)
        return
    try:
        async with asyncio.timeout(SCRIPTED_CALL_TIMEOUT_SECONDS):
            value = await learning_llm.grade_subjective(request)
            value = validate_grading_result(request, value)
    except TimeoutError:
        value = LearningLlmError("TIMEOUT")
    except LearningLlmError as error:
        value = error
    await asyncio.to_thread(_finish, engine, claim, attempt_id, value)
