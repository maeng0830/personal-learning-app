"""채점 결과와 불변 학습 입력을 저장합니다. 계산·공개 API·외부 호출은 후속입니다."""

import json
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning_event_storage import _record_learning_event
from personal_learning_app.learning_llm import (
    GenerationSlot,
    LearningLlmError,
    validate_grading_result,
    validate_slot_item,
)
from personal_learning_app.learning_models import (
    DailySession,
    GradingJob,
    GradingOutcome,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_grading_storage import _response_grading_context
from personal_learning_app.quiz_item_storage import _check_execution
from personal_learning_app.quiz_response import validate_submission
from personal_learning_app.quiz_response_storage import get_response, store_response
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    _require_flushed_quiz_state,
)

FINAL_GRADING_FAILURES = {
    "INPUT_COUNT_FAILED",
    "ATTEMPTS_EXHAUSTED",
    "INVALID_OUTPUT",
    "PERMANENT_ERROR",
    "NOT_CONFIGURED",
    "BUDGET_UNAVAILABLE",
}


def get_grading_outcome(session: Session, response_id: UUID) -> GradingOutcome | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(GradingOutcome)
            .where(GradingOutcome.response_id == response_id)
            .execution_options(populate_existing=True)
        )


def _outcome_values(
    version,
    status,
    score,
    feedback,
    reason,
    result,
    *,
    job=None,
    request_id=None,
    token=None,
    epoch=None,
):
    return dict(
        grading_version=version,
        status=status,
        score=score,
        max_score=1 if version == "mcq-v1" else 3,
        feedback=feedback,
        reason=reason,
        data=dict(
            schema_version=1,
            grading_version=version,
            status=status,
            result=result,
            job_id=str(job.id) if job is not None else None,
            request_id=str(request_id) if request_id is not None else None,
            execution_token=str(token) if token is not None else None,
            recovery_epoch=str(epoch) if epoch is not None else None,
        ),
    )


def _persist(session, response, values, existing=None):
    if existing is not None:
        if any(getattr(existing, key) != value for key, value in values.items()):
            raise QuizStorageError("GRADING_RESULT_CONFLICT")
        if existing.status == "GRADED":
            _record_learning_event(session, response, existing, "GRADED", create=False)
        return existing
    outcome = session.scalar(
        insert(GradingOutcome)
        .values(id=uuid4(), response_id=response.id, **values)
        .returning(GradingOutcome)
    )
    if outcome.status == "GRADED":
        _record_learning_event(session, response, outcome, "GRADED")
    return outcome


def store_mcq_response(session: Session, item_id: UUID, value: object) -> GradingOutcome:
    require_transaction(session)
    try:
        submission = validate_submission(value)
    except ValidationError, ValueError, TypeError:
        raise QuizStorageError("INVALID_ANSWER") from None
    if submission.answer.format != "MCQ":
        raise QuizStorageError("MCQ_REQUIRED")
    with session.no_autoflush:
        lock_knowledge_state(session)
        _lock_control(session)
        existed = get_response(session, item_id=item_id) is not None
        response = store_response(session, item_id, submission)
        existing = get_grading_outcome(session, response.id)
        if existing is not None:
            if existing.status == "GRADED":
                _record_learning_event(session, response, existing, "GRADED", create=False)
            return existing
        if existed:
            raise QuizStorageError("GRADING_RESULT_MISSING")
        try:
            selected = GenerationSlot.model_validate_json(
                json.dumps(response.input_snapshot["slot"])
            )
            question = validate_slot_item(selected, response.input_snapshot["item"])
            if question.format != "MCQ":
                raise ValueError("MCQ snapshot required")
        except ValidationError, ValueError, TypeError, KeyError:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID") from None
        score = int(response.answer["choice_id"] == question.correct_choice_id)
        outcome = _persist(
            session,
            response,
            _outcome_values(
                "mcq-v1",
                "GRADED",
                score,
                question.explanation,
                None,
                {
                    "choice_id": response.answer["choice_id"],
                    "correct_choice_id": question.correct_choice_id,
                },
            ),
        )
        if session_window(_now(session))[0] != session_window(response.accepted_at)[0]:
            raise QuizStorageError("DATE_CHANGED")
        return outcome


def _lock_context(session, response_id):
    control = _lock_control(session)
    daily = session.scalar(
        select(DailySession)
        .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
        .join(QuizSlot, QuizSlot.generation_job_id == QuizGenerationJob.id)
        .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
        .join(QuizResponse, QuizResponse.item_id == QuizItem.id)
        .where(QuizResponse.id == response_id)
        .with_for_update(of=DailySession)
        .execution_options(populate_existing=True)
    )
    if daily is None:
        raise QuizStorageError("RESPONSE_NOT_FOUND")
    job = session.scalar(
        select(GradingJob)
        .where(GradingJob.response_id == response_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    item = session.scalar(
        select(QuizItem)
        .join(QuizResponse, QuizResponse.item_id == QuizItem.id)
        .where(QuizResponse.id == response_id)
        .with_for_update(of=QuizItem)
        .execution_options(populate_existing=True)
    )
    response = session.scalar(
        select(QuizResponse)
        .where(QuizResponse.id == response_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return control, job, item, response


def _job_plan(job, response):
    if job is None:
        raise QuizStorageError("GRADING_JOB_MISSING")
    try:
        plan = GradingPlan.model_validate_json(json.dumps(job.input_snapshot))
        expected = _response_grading_context(response)
        if plan.request.model_dump(mode="json", include=set(expected)) != expected:
            raise ValueError("Request does not match response")
        return plan
    except ValidationError, ValueError, TypeError, KeyError:
        raise QuizStorageError("GRADING_PLAN_INVALID") from None


def _check_origin(existing, token, epoch):
    if existing is not None and (
        existing.data.get("execution_token") != str(token)
        or existing.data.get("recovery_epoch") != (str(epoch) if epoch is not None else None)
    ):
        raise QuizStorageError("EXECUTION_REPLACED")


def _require_running(session, control, job, item, token, epoch):
    if control.recovery_required:
        raise QuizStorageError("RECOVERY_REQUIRED")
    if item.invalidated_at is not None:
        raise QuizStorageError("ITEM_INVALIDATED")
    _check_execution(session, control, job, token, epoch)


def _finish(session, control, job, item, token, epoch, status):
    _require_running(session, control, job, item, token, epoch)
    deadline = job.lease_expires_at
    session.execute(
        update(GradingJob)
        .where(GradingJob.id == job.id)
        .values(
            status=status,
            execution_token=None,
            lease_expires_at=None,
            recovery_previous_status=None,
        )
    )
    if _now(session) >= deadline:
        raise QuizStorageError("EXECUTION_REPLACED")


def store_subjective_outcome(
    session: Session,
    response_id: UUID,
    value: object,
    *,
    execution_token: UUID,
    recovery_epoch: UUID | None,
) -> GradingOutcome:
    require_transaction(session)
    with session.no_autoflush:
        control, job, item, response = _lock_context(session, response_id)
        plan = _job_plan(job, response)
        existing = get_grading_outcome(session, response_id)
        if existing is None:
            _require_running(session, control, job, item, execution_token, recovery_epoch)
        else:
            _check_origin(existing, execution_token, recovery_epoch)
        try:
            result = validate_grading_result(plan.request, value)
        except LearningLlmError:
            raise QuizStorageError("INVALID_GRADING_RESULT") from None
        output = result.output
        values = _outcome_values(
            "subjective-grading-v1",
            output.status,
            output.score,
            output.feedback,
            output.uncertainty_reason,
            result.model_dump(mode="json"),
            job=job,
            request_id=plan.request.request_id,
            token=execution_token,
            epoch=recovery_epoch,
        )
        outcome = _persist(session, response, values, existing)
        if existing is None:
            _finish(session, control, job, item, execution_token, recovery_epoch, "SUCCEEDED")
        return outcome


def store_ungraded_outcome(
    session: Session,
    response_id: UUID,
    reason: str,
    *,
    execution_token: UUID,
    recovery_epoch: UUID | None,
) -> GradingOutcome:
    require_transaction(session)
    if not isinstance(reason, str) or reason not in FINAL_GRADING_FAILURES:
        raise QuizStorageError("INVALID_GRADING_FAILURE")
    status = "SKIPPED_BUDGET" if reason == "BUDGET_UNAVAILABLE" else "FAILED"
    feedback = (
        "예산 부족으로 채점하지 않았습니다."
        if status == "SKIPPED_BUDGET"
        else "채점 결과를 확정하지 못했습니다."
    )
    with session.no_autoflush:
        control, job, item, response = _lock_context(session, response_id)
        plan = _job_plan(job, response)
        existing = get_grading_outcome(session, response_id)
        if existing is None:
            _require_running(session, control, job, item, execution_token, recovery_epoch)
        else:
            _check_origin(existing, execution_token, recovery_epoch)
        outcome = _persist(
            session,
            response,
            _outcome_values(
                "subjective-grading-v1",
                status,
                None,
                feedback,
                reason,
                None,
                job=job,
                request_id=plan.request.request_id,
                token=execution_token,
                epoch=recovery_epoch,
            ),
            existing,
        )
        if existing is None:
            _finish(
                session,
                control,
                job,
                item,
                execution_token,
                recovery_epoch,
                "CANCELLED" if status == "SKIPPED_BUDGET" else "FAILED",
            )
        return outcome


def record_invalidated_outcome(session: Session, response_id: UUID) -> GradingOutcome:
    require_transaction(session)
    with session.no_autoflush:
        control, job, item, response = _lock_context(session, response_id)
        if item.invalidated_at is None:
            raise QuizStorageError("ITEM_NOT_INVALIDATED")
        existing = get_grading_outcome(session, response_id)
        if existing is not None:
            _record_learning_event(session, response, existing, "EXCLUDED", item=item)
            return existing
        subjective = response.answer["format"] == "SUBJECTIVE"
        plan = _job_plan(job, response) if job is not None else None
        if job is not None and job.status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            raise QuizStorageError("GRADING_RESULT_MISSING")
        outcome = _persist(
            session,
            response,
            _outcome_values(
                "subjective-grading-v1" if subjective else "mcq-v1",
                "INVALIDATED",
                None,
                "문항이 무효화되어 채점 결과를 반영하지 않았습니다.",
                "ITEM_INVALIDATED",
                None,
                job=job,
                request_id=plan.request.request_id if plan else None,
                epoch=control.recovery_epoch,
            ),
        )
        if job is not None:
            session.execute(
                update(GradingJob)
                .where(GradingJob.id == job.id)
                .values(
                    status="CANCELLED",
                    execution_token=None,
                    lease_expires_at=None,
                    recovery_previous_status=None,
                )
            )
        _record_learning_event(session, response, outcome, "EXCLUDED", item=item)
        return outcome
