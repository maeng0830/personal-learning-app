"""주관식 답변과 채점 작업을 같은 트랜잭션에 보존합니다. 외부 호출은 하지 않습니다."""

import json
from dataclasses import dataclass
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning_models import GradingJob, QuizResponse
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_response import validate_submission
from personal_learning_app.quiz_response_storage import get_response, store_response
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    _require_flushed_quiz_state,
)

UNFINISHED_GRADING_STATES = ("QUEUED", "RUNNING", "RETRY_WAIT")


@dataclass(frozen=True)
class SubjectiveSubmission:
    response: QuizResponse
    job: GradingJob


def get_grading_job(session: Session, response_id: UUID) -> GradingJob | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(GradingJob)
            .where(GradingJob.response_id == response_id)
            .execution_options(populate_existing=True)
        )


def _response_grading_context(response: QuizResponse) -> dict:
    snapshot = response.input_snapshot
    return dict(
        item_id=str(response.item_id),
        response_id=str(response.id),
        unit=snapshot["slot"]["unit"],
        question=snapshot["item"],
        answer=response.answer["text"],
        claims=[
            dict(vault_id=c["vault_id"], import_id=c["import_id"], claim=c["claim"])
            for c in snapshot["claims"]
        ],
    )


def _new_plan(
    response: QuizResponse,
    execution_backend: str | None,
    prompt_version: str | None,
    execution=None,
) -> GradingPlan:
    try:
        value = {
            "schema_version": 1,
            "execution_backend": execution_backend,
            "execution": execution.model_dump(mode="json") if execution else None,
            "request": {
                "schema_version": 1,
                "purpose": "SUBJECTIVE_GRADING",
                "request_id": str(uuid4()),
                "prompt_version": prompt_version,
                **_response_grading_context(response),
            },
        }
        return GradingPlan.model_validate_json(json.dumps(value))
    except ValidationError, ValueError, TypeError, KeyError:
        raise QuizStorageError("GRADING_PLAN_INVALID") from None


def store_subjective_response(
    session: Session,
    item_id: UUID,
    value: object,
    *,
    execution_backend: str | None,
    prompt_version: str | None,
    execution=None,
) -> SubjectiveSubmission:
    require_transaction(session)
    try:
        submission = validate_submission(value)
    except ValidationError, ValueError, TypeError:
        raise QuizStorageError("INVALID_ANSWER") from None
    if submission.answer.format != "SUBJECTIVE":
        raise QuizStorageError("SUBJECTIVE_REQUIRED")
    with session.no_autoflush:
        lock_knowledge_state(session)
        control = _lock_control(session)
        existed = get_response(session, item_id=item_id) is not None
        response = store_response(session, item_id, submission)
        job = get_grading_job(session, response.id)
        if job is not None:
            return SubjectiveSubmission(response, job)
        if existed:
            raise QuizStorageError("GRADING_JOB_MISSING")
        plan = _new_plan(response, execution_backend, prompt_version, execution)
        job = session.scalar(
            insert(GradingJob)
            .values(
                id=uuid4(),
                response_id=response.id,
                input_snapshot=plan.model_dump(mode="json"),
                recovery_epoch=control.recovery_epoch,
                next_run_at=_now(session),
            )
            .returning(GradingJob)
        )
        if session_window(_now(session))[0] != session_window(response.accepted_at)[0]:
            raise QuizStorageError("DATE_CHANGED")
        return SubjectiveSubmission(response, job)


def prepare_grading_restore(session: Session) -> int:
    """전역 복원 보류를 설정한 호출자가 같은 트랜잭션에서 실행합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control = _lock_control(session)
        if not control.recovery_required:
            raise QuizStorageError("RECOVERY_NOT_PREPARED")
        jobs = session.scalars(
            select(GradingJob)
            .where(GradingJob.status.in_((*UNFINISHED_GRADING_STATES, "BLOCKED_BY_RECOVERY")))
            .order_by(GradingJob.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        count = 0
        for job in jobs:
            if job.status != "BLOCKED_BY_RECOVERY":
                job.recovery_previous_status = job.status
                count += 1
            job.status = "BLOCKED_BY_RECOVERY"
            job.recovery_epoch = control.recovery_epoch
            job.execution_token = job.lease_expires_at = None
        session.flush()
        return count
