"""오늘 생성 명령의 준비 상태와 동일 작업 재사용을 판정합니다."""

import json

from pydantic import ValidationError
from sqlalchemy import select, update

from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning_models import (
    DailySession,
    GenerationRequest,
    LearningControl,
    QuizGenerationJob,
    QuizSlot,
)
from personal_learning_app.llm_budget import reconciliation_required
from personal_learning_app.llm_execution import check_budget, configured_execution, require_enabled
from personal_learning_app.quiz import GenerationPlan, session_window
from personal_learning_app.quiz_generation_finalization import (
    close_generation_for_knowledge,
    expire_generation,
    finalize_blocked_generation,
    generation_knowledge_uses,
)
from personal_learning_app.quiz_generation_retry import _inspect
from personal_learning_app.quiz_generation_service import (
    _check_current_knowledge,
    check_scripted_permission,
    generation_window,
)
from personal_learning_app.quiz_progress import close_abandoned_session
from personal_learning_app.quiz_queries import session_view
from personal_learning_app.quiz_selection import select_generation_plan
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    get_daily_generation,
    register_today_generation,
)


def _plan(job):
    try:
        return GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
    except ValidationError, ValueError:
        raise QuizStorageError("GENERATION_PLAN_INVALID") from None


def _configuration(settings, client, allowed, plan):
    if plan.execution is not None:
        require_enabled(plan.execution)
    elif (
        plan.execution_backend == "SCRIPTED"
        and client is not None
        and settings.app_env in {"development", "test"}
    ):
        check_scripted_permission(settings, client, allowed)
    else:
        raise QuizStorageError("NOT_CONFIGURED")


def _action(session, current, control, now, settings, client, allowed):
    if control.recovery_required:
        return "NONE", "RECOVERY_REQUIRED", None
    daily, job = current.session, current.job
    if daily is not None and (daily.published_at is not None or daily.status != "PLANNED"):
        return "NONE", daily.closed_reason, None
    if job is not None and job.status not in {"BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY"}:
        if job.status in {"QUEUED", "RUNNING", "RETRY_WAIT"}:
            plan = _plan(job)
            uses = generation_knowledge_uses(session, plan)
            if any(use.permanent_reason for use in uses):
                return "NONE", "KNOWLEDGE_CHANGED", None
            if any(not use.available for use in uses):
                return "NONE", "GENERATION_KNOWLEDGE_PENDING", None
            if plan.execution:
                try:
                    require_enabled(plan.execution)
                except QuizStorageError as error:
                    return "NONE", error.code, None
                if reconciliation_required(session, control):
                    return "NONE", "COST_RECONCILIATION_REQUIRED", None
        return "NONE", None, None
    if (
        control.projection_rebuild_required
        or control.source_version != control.published_source_version
    ):
        return "NONE", "LEARNING_STATE_PENDING", None
    try:
        if job is not None:
            if job.recovery_epoch != control.recovery_epoch:
                raise QuizStorageError("RECOVERY_REQUIRED")
            if job.status == "BLOCKED_BY_RECOVERY" and job.recovery_approved_at is None:
                raise QuizStorageError("RECOVERY_APPROVAL_REQUIRED")
            plan = _plan(job)
            if (
                daily.planned_count != len(plan.slots)
                or session_window(plan.selected_at)[0] != daily.session_date
            ):
                raise QuizStorageError("GENERATION_PLAN_INVALID")
            uses = generation_knowledge_uses(session, plan)
            if any(use.permanent_reason for use in uses):
                if job.recovery_approved_at is not None:
                    # 복구 승인 후의 철회 마감도 오늘 화면 POST에서만 공개/종료합니다.
                    return "RESUME", None, plan
                raise QuizStorageError("KNOWLEDGE_CHANGED")
            if any(not use.available for use in uses):
                raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")
            count = session.scalar(
                select(QuizSlot.id).where(QuizSlot.generation_job_id == job.id).limit(1)
            )
            request_id = None
            if count is not None:
                result = _inspect(session, None, job, plan)
                if result.action == "COMPLETE":
                    # 신규 호출이 없는 공개/실패 마감은 비용 허가와 호출 시간 여유가 불필요합니다.
                    return "RESUME", None, plan
                request_id = result.request_id
                due = max(now, job.next_run_at, result.next_run_at or now)
            elif session.scalar(
                select(GenerationRequest.id).where(GenerationRequest.job_id == job.id).limit(1)
            ):
                raise QuizStorageError("GENERATION_PLAN_INVALID")
            else:
                due = max(now, job.next_run_at)
            if due + generation_window(plan) > daily.deadline_at:
                raise QuizStorageError("GENERATION_DEADLINE")
            _configuration(settings, client, allowed, plan)
            if plan.execution:
                check_budget(session, control, plan.execution, request_id)
            return "RESUME", None, plan
        execution = None
        if client is None:
            execution = configured_execution(session, "QUIZ_GENERATION")
            require_enabled(configured_execution(session, "SUBJECTIVE_GRADING"))
            check_budget(session, control, execution)
        elif settings.app_env in {"development", "test"}:
            check_scripted_permission(settings, client, allowed)
        else:
            raise QuizStorageError("NOT_CONFIGURED")
        plan = select_generation_plan(session, now, execution=execution)
        if plan is None:
            raise QuizStorageError("NO_ELIGIBLE_UNITS")
        if execution and now + generation_window(plan) > session_window(now)[1]:
            raise QuizStorageError("GENERATION_DEADLINE")
        return "START", None, plan
    except QuizStorageError as error:
        return "NONE", error.code, None
    except ValidationError:
        # 크기 상한 등 고정 계획의 계약을 충족하지 못하면 등록하지 않습니다.
        return "NONE", "GENERATION_PLAN_INVALID", None


def today_view(session, settings, client, allowed):
    now = _now(session)
    current = get_daily_generation(session, session_window(now)[0])
    control = session.get(LearningControl, 1, populate_existing=True)
    action, reason, _ = _action(session, current, control, now, settings, client, allowed)
    return dict(
        session_date=current.session_date,
        session=session_view(session, current.session, now) if current.session else None,
        job={"id": current.job.id, "status": current.job.status} if current.job else None,
        generation_action=action,
        reason=reason,
        learning_state=dict(
            recovery_required=control.recovery_required,
            pending=control.projection_rebuild_required
            or control.source_version != control.published_source_version,
            source_version=control.source_version,
            published_source_version=control.published_source_version,
        ),
    )


def generate_today(session, settings, client, allowed):
    lock_knowledge_state(session)
    control = _lock_control(session)
    now = _now(session)
    day = session_window(now)[0]
    current = get_daily_generation(session, day)
    publication_plan = None
    if current.job is not None:
        # 지식 철회는 설정/호출 허가와 관계없이 미완성 작업만 안전하게 종료합니다.
        if (
            not control.recovery_required
            and not control.projection_rebuild_required
            and control.source_version == control.published_source_version
        ):
            closed = close_generation_for_knowledge(session, current.job.id)
            if closed is None:
                closed = finalize_blocked_generation(session, current.job.id)
            if closed is not None and closed.item_ids:
                full_plan = _plan(current.job)
                numbers = set(
                    session.scalars(
                        select(QuizSlot.slot_no).where(
                            QuizSlot.generation_job_id == current.job.id,
                            QuizSlot.status == "VALIDATED",
                        )
                    )
                )
                publication_plan = full_plan.model_copy(
                    update={
                        "slots": tuple(slot for slot in full_plan.slots if slot.slot_no in numbers)
                    }
                )
        current = get_daily_generation(session, day)
    action, reason, plan = _action(session, current, control, now, settings, client, allowed)
    if action == "NONE":
        if current.job is None or (
            current.job.status in {"BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY"}
        ):
            raise QuizStorageError(reason or "SESSION_CLOSED")
    else:
        # 생성 명령에서만 과거 공개 세션의 자정 종료를 기록합니다.
        for daily in session.scalars(
            select(DailySession)
            .where(DailySession.deadline_at <= now)
            .order_by(DailySession.id)
            .with_for_update()
        ):
            close_abandoned_session(session, daily, now)
            if daily.status == "PLANNED" and daily.published_at is None:
                old_job = session.scalar(
                    select(QuizGenerationJob).where(QuizGenerationJob.session_id == daily.id)
                )
                if old_job and old_job.status in {
                    "QUEUED",
                    "RUNNING",
                    "RETRY_WAIT",
                    "BLOCKED_BY_BUDGET",
                }:
                    expire_generation(session, old_job.id)
        if action == "START":
            register_today_generation(session, plan)
        else:
            # 같은 ID와 snapshot, 요청/시도 원장을 유지합니다. backoff도 당기지 않습니다.
            job = session.scalar(
                select(QuizGenerationJob)
                .where(QuizGenerationJob.id == current.job.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            session.execute(
                update(QuizGenerationJob)
                .where(QuizGenerationJob.id == job.id)
                .values(
                    status="QUEUED",
                    recovery_previous_status=None,
                )
            )
            session.execute(
                update(DailySession)
                .where(DailySession.id == current.session.id)
                .values(generation_status="QUEUED")
            )
        _check_current_knowledge(session, plan)
    if session_window(_now(session))[0] != day:
        raise QuizStorageError("DATE_CHANGED")
    result = today_view(session, settings, client, allowed)
    if result["session_date"] != day:
        raise QuizStorageError("DATE_CHANGED")
    return result, plan if action in {"START", "RESUME"} else publication_plan
