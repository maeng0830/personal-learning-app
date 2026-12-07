"""호출자 소유 트랜잭션에서 세션과 생성 작업을 등록합니다."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import (
    DailySession,
    GenerationAttempt,
    GenerationRequest,
    GenerationRequestSlot,
    GradingAttempt,
    GradingJob,
    GradingOutcome,
    LearningControl,
    LearningEvent,
    LearningReplayJob,
    LearningUnitState,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
    RecipeState,
)
from personal_learning_app.quiz import GenerationPlan, session_window

UNFINISHED_GENERATION_STATES = (
    "QUEUED",
    "RUNNING",
    "RETRY_WAIT",
    "BLOCKED_BY_BUDGET",
    "BLOCKED_BY_RECOVERY",
)


class QuizStorageError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class DailyGeneration:
    session_date: date
    session: DailySession | None
    job: QuizGenerationJob | None


def _now(session: Session) -> datetime:
    with session.no_autoflush:
        return session.scalar(select(func.clock_timestamp())).astimezone(UTC)


def _require_flushed_quiz_state(session: Session) -> None:
    if any(
        isinstance(
            row,
            (
                LearningControl,
                DailySession,
                GenerationAttempt,
                GenerationRequest,
                GenerationRequestSlot,
                QuizGenerationJob,
                QuizSlot,
                QuizItem,
                QuizItemClaim,
                QuizResponse,
                GradingJob,
                GradingAttempt,
                GradingOutcome,
                LearningEvent,
                LearningReplayJob,
                LearningUnitState,
                RecipeState,
            ),
        )
        and session.is_modified(row, include_collections=False)
        for row in session.dirty
    ):
        raise QuizStorageError("PENDING_QUIZ_CHANGES")


def _lock_control(session: Session) -> LearningControl:
    _require_flushed_quiz_state(session)
    row = session.scalar(
        select(LearningControl)
        .where(LearningControl.id == 1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise QuizStorageError("CONTROL_NOT_INITIALIZED")
    return row


def get_daily_generation(session: Session, day: date) -> DailyGeneration:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        row = session.execute(
            select(DailySession, QuizGenerationJob)
            .outerjoin(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
            .where(DailySession.session_date == day)
            .execution_options(populate_existing=True)
        ).one_or_none()
    return DailyGeneration(day, *(row if row is not None else (None, None)))


def get_today_generation(session: Session) -> DailyGeneration:
    return get_daily_generation(session, session_window(_now(session))[0])


def register_today_generation(session: Session, plan: GenerationPlan | None) -> DailyGeneration:
    require_transaction(session)
    with session.no_autoflush:
        control = _lock_control(session)
        if control.recovery_required:
            raise QuizStorageError("RECOVERY_REQUIRED")
        if (
            control.projection_rebuild_required
            or control.source_version != control.published_source_version
        ):
            raise QuizStorageError("LEARNING_STATE_PENDING")
        now = _now(session)
        day, deadline = session_window(now)
        current = get_daily_generation(session, day)
        if current.job is None:
            daily = current.session
            if daily is not None:
                daily = session.scalar(
                    select(DailySession)
                    .where(DailySession.id == daily.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if daily.status != "PLANNED" or daily.generation_status != "PENDING":
                    raise QuizStorageError("SESSION_CLOSED")
            if plan is None:
                raise QuizStorageError("GENERATION_PLAN_REQUIRED")
            if plan.selected_at > now or session_window(plan.selected_at)[0] != day:
                raise QuizStorageError("SELECTION_EXPIRED")
            if daily is None:
                daily = session.scalar(
                    insert(DailySession)
                    .values(id=uuid4(), session_date=day, deadline_at=deadline)
                    .on_conflict_do_nothing(constraint="daily_sessions_date")
                    .returning(DailySession)
                )
                if daily is None:
                    raise QuizStorageError("SESSION_CONFLICT")
            job = session.scalar(
                insert(QuizGenerationJob)
                .values(
                    id=uuid4(),
                    session_id=daily.id,
                    input_snapshot=plan.model_dump(mode="json"),
                    recovery_epoch=control.recovery_epoch,
                    next_run_at=now,
                )
                .returning(QuizGenerationJob)
            )
            session.execute(
                update(DailySession)
                .where(DailySession.id == daily.id)
                .values(planned_count=len(plan.slots), generation_status="QUEUED")
            )
            current = DailyGeneration(day, daily, job)
        if session_window(_now(session))[0] != day:
            raise QuizStorageError("DATE_CHANGED")
        return current


def prepare_generation_restore(session: Session) -> int:
    require_transaction(session)
    with session.no_autoflush:
        control = _lock_control(session)
        epoch = control.recovery_epoch if control.recovery_required else uuid4()
        daily_rows = session.scalars(
            select(DailySession)
            .where(
                DailySession.id.in_(
                    select(QuizGenerationJob.session_id).where(
                        QuizGenerationJob.status.in_(UNFINISHED_GENERATION_STATES)
                    )
                )
            )
            .order_by(DailySession.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        jobs = session.scalars(
            select(QuizGenerationJob)
            .where(QuizGenerationJob.status.in_(UNFINISHED_GENERATION_STATES))
            .order_by(QuizGenerationJob.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        if any(daily.published_at is not None or daily.status != "PLANNED" for daily in daily_rows):
            raise QuizStorageError("SESSION_STATE_CONFLICT")
        control.recovery_epoch = epoch
        control.recovery_required = True
        control.projection_rebuild_required = True
        for daily in daily_rows:
            daily.generation_status = "BLOCKED_BY_RECOVERY"
        newly_blocked = 0
        for job in jobs:
            if job.status != "BLOCKED_BY_RECOVERY":
                job.recovery_previous_status = job.status
                newly_blocked += 1
            job.status = "BLOCKED_BY_RECOVERY"
            job.recovery_epoch = epoch
            job.execution_token = job.lease_expires_at = job.recovery_approved_at = None
        session.flush()
        return newly_blocked
