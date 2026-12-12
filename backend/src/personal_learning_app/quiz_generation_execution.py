"""기존 생성 작업의 점유·lease를 관리합니다. 외부 호출과 공개는 별도입니다."""

from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import DailySession, QuizGenerationJob
from personal_learning_app.quiz_item_storage import (
    _check_date,
    _check_execution,
    _check_generation,
    _lock_generation,
    _lock_generation_context,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now

GENERATION_LEASE = timedelta(seconds=60)


@dataclass(frozen=True)
class GenerationExecutionClaim:
    job_id: UUID
    execution_token: UUID = field(repr=False)
    recovery_epoch: UUID | None


def claim_generation(session: Session, job_id: UUID) -> GenerationExecutionClaim | None:
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job = _lock_generation_context(session, job_id)
        if job.status not in {"QUEUED", "RUNNING", "RETRY_WAIT"}:
            return None
        if job.recovery_epoch != control.recovery_epoch:
            raise QuizStorageError("EXECUTION_REPLACED")
        _check_generation(session, daily, job)
        if daily.generation_status != job.status:
            raise QuizStorageError("SESSION_STATE_CONFLICT")
        now = _now(session)
        if job.status == "RUNNING":
            if job.lease_expires_at > now:
                return None
        elif job.next_run_at > now:
            return None
        claim = GenerationExecutionClaim(job.id, uuid4(), control.recovery_epoch)
        deadline = min(now + GENERATION_LEASE, daily.deadline_at)
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(
                status="RUNNING",
                execution_token=claim.execution_token,
                lease_expires_at=deadline,
            )
        )
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily.id)
            .values(generation_status="RUNNING")
        )
        _check_date(session, daily)
        if _now(session) >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
        return claim


def renew_generation(
    session: Session, claim: GenerationExecutionClaim, *, duration=GENERATION_LEASE
):
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, _ = _lock_generation(session, claim.job_id)
        _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)
        if daily.generation_status != "RUNNING":
            raise QuizStorageError("SESSION_STATE_CONFLICT")
        previous_deadline = job.lease_expires_at
        deadline = min(_now(session) + duration, daily.deadline_at)
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(lease_expires_at=deadline)
        )
        _check_date(session, daily)
        if _now(session) >= previous_deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
        return deadline


def release_generation(session: Session, claim: GenerationExecutionClaim) -> None:
    """같은 작업을 재시도 대기로 돌리고 저장된 입력과 다음 실행 시각을 보존합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, _ = _lock_generation(session, claim.job_id)
        _check_execution(session, control, job, claim.execution_token, claim.recovery_epoch)
        if daily.generation_status != "RUNNING":
            raise QuizStorageError("SESSION_STATE_CONFLICT")
        deadline = job.lease_expires_at
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(status="RETRY_WAIT", execution_token=None, lease_expires_at=None)
        )
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily.id)
            .values(generation_status="RETRY_WAIT")
        )
        _check_date(session, daily)
        if _now(session) >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
