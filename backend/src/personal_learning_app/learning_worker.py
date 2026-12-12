"""등록된 생성·채점·replay 작업을 처리합니다. 새 일일 세션과 작업은 만들지 않습니다."""

import asyncio
import logging
from contextlib import suppress
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from personal_learning_app.learning_models import (
    DailySession,
    GradingJob,
    LearningControl,
    LearningReplayJob,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.learning_replay_publication import (
    calculate_learning_replay,
    publish_learning_replay,
)
from personal_learning_app.learning_replay_storage import (
    _check_replay_execution,
    _lock_replay,
    claim_learning_replay,
    release_learning_replay,
    renew_learning_replay,
)
from personal_learning_app.llm_budget import reconciliation_required
from personal_learning_app.openai_client import execution_approved, openai_api_key
from personal_learning_app.quiz_generation_execution import claim_generation, release_generation
from personal_learning_app.quiz_generation_finalization import (
    close_generation_for_knowledge,
    expire_generation,
    finalize_generation,
)
from personal_learning_app.quiz_generation_retry import (
    inspect_generation_continuation,
    schedule_generation_continuation,
)
from personal_learning_app.quiz_generation_service import (
    _context,
    check_scripted_permission,
    generate_openai_drafts,
    generate_scripted_drafts,
    generation_window,
)
from personal_learning_app.quiz_grading_execution import (
    claim_grading,
    defer_grading,
    grade_response,
)
from personal_learning_app.quiz_item_storage import ensure_generation_slots
from personal_learning_app.quiz_storage import QuizStorageError, _now

logger = logging.getLogger(__name__)
POLL_SECONDS = 1
ERROR_DELAY_SECONDS = 5
REPLAY_HEARTBEAT_SECONDS = 15


async def complete_before_cancel(awaitable):
    """to_thread의 DB 작업이 끝나기 전에 연결 풀을 정리하지 않습니다."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


def _due(model, now):
    return or_(
        and_(model.status.in_(("QUEUED", "RETRY_WAIT")), model.next_run_at <= now),
        and_(model.status == "RUNNING", model.lease_expires_at <= now),
    )


def _available_control(session):
    control = session.scalar(
        select(LearningControl).where(LearningControl.id == 1).with_for_update(skip_locked=True)
    )
    return control if control is not None and not control.recovery_required else None


def _claim_replay(engine):
    with Session(engine) as session, session.begin():
        control = _available_control(session)
        if control is None or (
            not control.projection_rebuild_required
            and control.source_version == control.published_source_version
        ):
            return None
        job = session.scalar(
            select(LearningReplayJob)
            .where(
                _due(LearningReplayJob, _now(session)),
                LearningReplayJob.recovery_epoch.is_not_distinct_from(control.recovery_epoch),
            )
            .order_by(LearningReplayJob.next_run_at, LearningReplayJob.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        return claim_learning_replay(session, job.id) if job is not None else None


def _claim_generation(engine, calls_allowed):
    with Session(engine) as session, session.begin():
        control = _available_control(session)
        if (
            control is None
            or control.projection_rebuild_required
            or (control.source_version != control.published_source_version)
        ):
            return None
        now = _now(session)
        backend = QuizGenerationJob.input_snapshot["execution_backend"].astext
        permitted = False
        if calls_allowed:
            permitted = backend == "SCRIPTED"
        elif (
            execution_approved()
            and openai_api_key()
            and not reconciliation_required(session, control)
        ):
            permitted = backend == "OPENAI"
        # 세션을 먼저 잠그고 job을 나중에 잠급니다. 역순으로 기존 서비스를 호출하지 않습니다.
        daily = session.scalar(
            select(DailySession)
            .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
            .where(
                DailySession.status == "PLANNED",
                DailySession.published_at.is_(None),
                QuizGenerationJob.recovery_epoch.is_not_distinct_from(control.recovery_epoch),
                or_(
                    and_(
                        DailySession.deadline_at <= now,
                        QuizGenerationJob.status.in_(
                            ("QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_BUDGET")
                        ),
                    ),
                    and_(DailySession.deadline_at > now, _due(QuizGenerationJob, now), permitted),
                ),
            )
            .order_by(DailySession.deadline_at, QuizGenerationJob.next_run_at, QuizGenerationJob.id)
            .with_for_update(of=DailySession, skip_locked=True)
            .limit(1)
        )
        if daily is None:
            return None
        job = session.scalar(
            select(QuizGenerationJob)
            .where(QuizGenerationJob.session_id == daily.id)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        if daily.deadline_at <= _now(session):
            expire_generation(session, job.id)
            return None
        return claim_generation(session, job.id)


def _claim_grading(engine):
    with Session(engine) as session, session.begin():
        control = _available_control(session)
        if control is None:
            return None
        now = _now(session)
        permitted = (
            GradingJob.input_snapshot["execution_backend"].astext != "OPENAI"
            if reconciliation_required(session, control)
            else True
        )
        daily = session.scalar(
            select(DailySession)
            .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
            .join(QuizSlot, QuizSlot.generation_job_id == QuizGenerationJob.id)
            .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
            .join(QuizResponse, QuizResponse.item_id == QuizItem.id)
            .join(GradingJob, GradingJob.response_id == QuizResponse.id)
            .where(
                _due(GradingJob, now),
                permitted,
                GradingJob.recovery_epoch.is_not_distinct_from(control.recovery_epoch),
                QuizItem.invalidated_at.is_(None),
            )
            .order_by(GradingJob.next_run_at, GradingJob.id)
            .with_for_update(of=DailySession, skip_locked=True)
            .limit(1)
        )
        if daily is None:
            return None
        job = session.scalar(
            select(GradingJob)
            .join(QuizResponse, QuizResponse.id == GradingJob.response_id)
            .join(QuizItem, QuizItem.id == QuizResponse.item_id)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .where(
                QuizGenerationJob.session_id == daily.id,
                _due(GradingJob, now),
                permitted,
                GradingJob.recovery_epoch.is_not_distinct_from(control.recovery_epoch),
                QuizItem.invalidated_at.is_(None),
            )
            .order_by(GradingJob.next_run_at, GradingJob.id)
            .with_for_update(of=GradingJob, skip_locked=True)
            .limit(1)
        )
        return claim_grading(session, job.id) if job else None


def _defer_grading(engine, claim):
    with Session(engine) as session, session.begin():
        defer_grading(session, claim)


def _generation_step(engine, claim, *, after_call=False):
    with Session(engine) as session, session.begin():
        _, daily, _, plan = _context(session, claim)
        if close_generation_for_knowledge(session, claim.job_id) is not None:
            return None
        ensure_generation_slots(session, claim.job_id)
        result = inspect_generation_continuation(session, claim)
        now = _now(session)
        window = generation_window(plan)
        if (
            not after_call
            and result.action == "CALL"
            and result.next_run_at <= now
            and now + window <= daily.deadline_at
        ):
            return result, plan.execution_backend
        result = schedule_generation_continuation(session, claim)
        if result.action in {"COMPLETE", "DEADLINE"}:
            finalize_generation(session, claim)
        return None


def _stop_generation(engine, claim, reason):
    with Session(engine) as session, session.begin():
        finalize_generation(session, claim, stop_reason=reason)


def _publish_replay(engine, calculation):
    with Session(engine) as session, session.begin():
        publish_learning_replay(session, calculation)


def _renew_replay(engine, claim):
    with Session(engine) as session, session.begin():
        renew_learning_replay(session, claim)


def _defer_replay(engine, claim):
    with Session(engine) as session, session.begin():
        control, job = _lock_replay(session, claim.job_id)
        _check_replay_execution(session, control, job, claim)
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == job.id)
            .values(
                next_run_at=max(
                    job.next_run_at, _now(session) + timedelta(seconds=ERROR_DELAY_SECONDS)
                )
            )
        )
        release_learning_replay(session, claim)


def _defer_generation(engine, claim):
    with Session(engine) as session, session.begin():
        _, _, job, _ = _context(session, claim)
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(
                next_run_at=max(
                    job.next_run_at, _now(session) + timedelta(seconds=ERROR_DELAY_SECONDS)
                )
            )
        )
        release_generation(session, claim)


def _report(error):
    logger.warning(
        "learning_worker_deferred",
        extra={
            "error_code": error.code
            if isinstance(error, QuizStorageError)
            else "WORKER_UNAVAILABLE"
        },
        exc_info=(type(error), error, error.__traceback__),
    )


class LearningWorker:
    def __init__(self, database, settings, *, learning_llm=None, budget_allowed=False):
        if type(budget_allowed) is not bool:
            raise QuizStorageError("GENERATION_PERMISSION_INVALID")
        if budget_allowed:
            check_scripted_permission(settings, learning_llm, budget_allowed)
        self.database = database
        self.engine = database.engine
        self.settings = settings
        self.learning_llm = learning_llm
        self.budget_allowed = budget_allowed

    async def _calculate_replay(self, claim):
        task = asyncio.create_task(asyncio.to_thread(calculate_learning_replay, self.engine, claim))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=REPLAY_HEARTBEAT_SECONDS)
                if done:
                    return task.result()
                await complete_before_cancel(asyncio.to_thread(_renew_replay, self.engine, claim))
        finally:
            with suppress(Exception):
                await complete_before_cancel(task)

    async def _replay(self):
        claim = await complete_before_cancel(asyncio.to_thread(_claim_replay, self.engine))
        if claim is None:
            return
        try:
            calculation = await complete_before_cancel(self._calculate_replay(claim))
            await complete_before_cancel(
                asyncio.to_thread(_publish_replay, self.engine, calculation)
            )
        except Exception:
            # 계산 결과를 버리더라도 원본·job을 보존하고 같은 job에서 최신 입력을 다시 읽습니다.
            try:
                await complete_before_cancel(asyncio.to_thread(_defer_replay, self.engine, claim))
            except Exception as error:
                _report(error)
            raise

    async def _generation(self):
        claim = await complete_before_cancel(
            asyncio.to_thread(_claim_generation, self.engine, self.budget_allowed)
        )
        if claim is None:
            return
        try:
            result = await complete_before_cancel(
                asyncio.to_thread(_generation_step, self.engine, claim)
            )
            if result is not None:
                result, backend = result
                if backend == "OPENAI":
                    try:
                        await complete_before_cancel(
                            generate_openai_drafts(self.engine, claim, result.request_id)
                        )
                    except QuizStorageError as error:
                        if error.code not in {"BUDGET_UNAVAILABLE", "INPUT_COUNT_FAILED"}:
                            raise
                        await complete_before_cancel(
                            asyncio.to_thread(_stop_generation, self.engine, claim, error.code)
                        )
                        return
                else:
                    await complete_before_cancel(
                        generate_scripted_drafts(
                            self.engine,
                            claim,
                            result.request_id,
                            uuid4(),
                            result.slot_nos,
                            settings=self.settings,
                            learning_llm=self.learning_llm,
                            budget_allowed=self.budget_allowed,
                        )
                    )
                await complete_before_cancel(
                    asyncio.to_thread(_generation_step, self.engine, claim, after_call=True)
                )
        except Exception:
            try:
                await complete_before_cancel(
                    asyncio.to_thread(_defer_generation, self.engine, claim)
                )
            except Exception as error:
                _report(error)
            raise

    async def _grading(self):
        claim = await complete_before_cancel(asyncio.to_thread(_claim_grading, self.engine))
        if claim is None:
            return
        try:
            await complete_before_cancel(
                grade_response(
                    self.engine,
                    claim,
                    settings=self.settings,
                    learning_llm=self.learning_llm,
                    budget_allowed=self.budget_allowed,
                )
            )
        except Exception:
            try:
                await complete_before_cancel(asyncio.to_thread(_defer_grading, self.engine, claim))
            except Exception as error:
                _report(error)
            raise

    async def run_once(self, stop=None):
        if (
            await complete_before_cancel(asyncio.to_thread(self.database.readiness_code))
            is not None
        ):
            return True
        failed = False
        for process in (self._replay, self._generation, self._grading):
            if stop is not None and stop.is_set():
                break
            try:
                await process()
            except Exception as error:
                _report(error)
                failed = True
        return failed

    async def run(self, stop):
        logger.info("learning_worker_started")
        try:
            while not stop.is_set():
                failed = await self.run_once(stop)
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(), ERROR_DELAY_SECONDS if failed else POLL_SECONDS
                    )
        finally:
            logger.info("learning_worker_stopped")
