"""복원 작업을 읽기 전용으로 계획하고 재검사 뒤 원자적으로 전이합니다. LLM을 호출하지 않습니다."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import insert, select, text, update
from sqlalchemy.orm import Session

from personal_learning_app import learning_models
from personal_learning_app.auth import AdminCredential
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.knowledge_models import KnowledgeBlock, KnowledgeImport, KnowledgeScope
from personal_learning_app.learning_event_storage import response_learning_input
from personal_learning_app.learning_models import (
    DailySession,
    GradingJob,
    LearningControl,
    LearningReplayJob,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.learning_replay_input import read_learning_observations
from personal_learning_app.learning_replay_publication import _check_current_knowledge
from personal_learning_app.learning_replay_storage import _recovery_heads
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_generation_finalization import (
    _store_expiration,
    generation_knowledge_uses,
)
from personal_learning_app.quiz_generation_requests import RETRYABLE_ERRORS
from personal_learning_app.quiz_generation_retry import _inspect
from personal_learning_app.quiz_generation_service import (
    CALL_COMMIT_MARGIN_SECONDS,
    SCRIPTED_CALL_TIMEOUT_SECONDS,
)
from personal_learning_app.quiz_grading_execution import _last_attempt
from personal_learning_app.quiz_item_storage import _check_claim_versions
from personal_learning_app.quiz_knowledge import item_knowledge_use
from personal_learning_app.quiz_outcome_storage import (
    _job_plan,
    _outcome_values,
    _persist,
    get_grading_outcome,
    record_invalidated_outcome,
)
from personal_learning_app.quiz_progress import refresh_response_progress
from personal_learning_app.quiz_storage import QuizStorageError, _lock_control, _now
from personal_learning_app.quiz_today import _configuration, _plan


@dataclass(frozen=True)
class RecoveryDecision:
    kind: str
    job_id: UUID | None
    status: str | None
    previous_status: str | None
    action: str
    reason: str
    next_run_at: datetime | None = None


@dataclass(frozen=True)
class RecoveryPlan:
    epoch: UUID | None
    recovery_required: bool
    decisions: tuple[RecoveryDecision, ...]
    fingerprint: str = field(repr=False)


def _fingerprint(session):
    # 원문은 출력/계획 객체에 남기지 않습니다. control 잠금으로 직렬화되는 학습 입력과
    # 지식 잠금으로 보호되는 head/등록 version을 함께 비교합니다.
    tables = [
        table
        for table in learning_models.Base.metadata.sorted_tables
        if table.name
        in {
            "learning_control",
            "learning_units",
            "learning_unit_states",
            "generation_recipes",
            "recipe_states",
            "daily_sessions",
            "quiz_generation_jobs",
            "quiz_slots",
            "quiz_items",
            "quiz_item_claims",
            "generation_requests",
            "generation_request_slots",
            "generation_attempts",
            "responses",
            "grading_jobs",
            "grading_attempts",
            "grading_outcomes",
            "learning_events",
            "learning_replay_jobs",
        }
    ] + [KnowledgeScope.__table__, KnowledgeBlock.__table__]
    digest = hashlib.sha256()
    for table in tables:
        digest.update(table.name.encode())
        for row in session.execute(select(table).order_by(*table.primary_key)).mappings():
            digest.update(json.dumps(dict(row), sort_keys=True, default=str).encode())
    return digest.hexdigest()


def _require_fresh_imports(session, import_ids):
    for import_id in set(import_ids):
        original = session.get(KnowledgeImport, import_id)
        scope = session.get(KnowledgeScope, original.scope_key) if original else None
        if scope is None or scope.sync_state != "READY" or scope.requires_new_revision:
            raise QuizStorageError("LATEST_FULL_REQUIRED")


def _item_imports(session, item_id):
    return session.scalars(select(QuizItemClaim.import_id).where(QuizItemClaim.item_id == item_id))


def _generation_decision(session, job, now, settings, client, allowed):
    daily = session.get(DailySession, job.session_id)
    if daily.published_at is not None or daily.status != "PLANNED":
        raise QuizStorageError("SESSION_STATE_CONFLICT")
    if daily.deadline_at <= now:
        return "EXPIRE", "GENERATION_EXPIRED", None
    plan = _plan(job)
    _check_claim_versions(session, plan)
    if (
        len(plan.slots) != daily.planned_count
        or session_window(plan.selected_at)[0] != daily.session_date
    ):
        raise QuizStorageError("GENERATION_PLAN_INVALID")
    _require_fresh_imports(session, (c.import_id for s in plan.slots for c in s.claims))
    uses = generation_knowledge_uses(session, plan)
    permanent = any(use.permanent_reason for use in uses)
    if not permanent and any(not use.available for use in uses):
        raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")
    has_slots = session.scalar(
        select(QuizSlot.id).where(QuizSlot.generation_job_id == job.id).limit(1)
    )
    result = _inspect(session, None, job, plan) if has_slots else None
    if not permanent and (result is None or result.action != "COMPLETE"):
        due = (
            max(job.next_run_at, result.next_run_at or job.next_run_at)
            if result
            else job.next_run_at
        )
        if (
            max(now, due)
            + timedelta(seconds=SCRIPTED_CALL_TIMEOUT_SECONDS + CALL_COMMIT_MARGIN_SECONDS)
            > daily.deadline_at
        ):
            raise QuizStorageError("GENERATION_DEADLINE")
        try:
            _configuration(settings, client, allowed)
        except QuizStorageError as error:
            if (
                error.code != "BUDGET_UNAVAILABLE"
                or job.recovery_previous_status != "BLOCKED_BY_BUDGET"
            ):
                raise
    if job.recovery_approved_at is not None:
        return "KEEP", "ALREADY_APPROVED", None
    return "APPROVE", "TODAY_POST_REQUIRED", None


def _grading_decision(session, job, settings, client, allowed):
    response = session.get(QuizResponse, job.response_id)
    if get_grading_outcome(session, response.id) is not None:
        raise QuizStorageError("GRADING_RESULT_CONFLICT")
    plan = _job_plan(job, response)
    try:
        # 미채점 입력은 NULL 점수로 검증하며 결과/이벤트와 시도를 새로 만들지 않습니다.
        response_learning_input(session, response, score=None, max_score=3, valid=True)
    except QuizStorageError:
        raise QuizStorageError("REQUIRES_REVIEW") from None
    item = session.get(QuizItem, response.item_id)
    _require_fresh_imports(session, _item_imports(session, item.id))
    if item_knowledge_use(session, item.id).permanent_reason:
        return "INVALIDATE", "ITEM_INVALIDATED", None
    last = _last_attempt(session, job, plan)
    if last and (
        last.status == "RESPONDED"
        or (last.status == "FAILED" and last.error_code not in RETRYABLE_ERRORS)
    ):
        raise QuizStorageError("REQUIRES_REVIEW")
    if last and last.attempt_no == 3:
        return "FAIL", "ATTEMPTS_EXHAUSTED", None
    _configuration(settings, client, allowed)
    due = job.next_run_at
    if last:
        retry_at = (
            last.retry_not_before
            if last.status == "FAILED"
            else last.started_at + timedelta(seconds=2**last.attempt_no)
        )
        if retry_at is None:
            raise QuizStorageError("REQUIRES_REVIEW")
        due = max(due, retry_at)
    return "RESUME", "EXISTING_JOB", due


def _replay_decision(session, control):
    active = session.scalar(
        select(LearningReplayJob).where(
            LearningReplayJob.status.in_(("QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY"))
        )
    )
    previous = active or session.scalar(
        select(LearningReplayJob)
        .where(
            LearningReplayJob.recovery_epoch == control.recovery_epoch,
            LearningReplayJob.closed_reason.is_distinct_from("RECOVERY_SUPERSEDED"),
        )
        .order_by(LearningReplayJob.created_at.desc(), LearningReplayJob.id.desc())
        .limit(1)
    )
    decision = dict(
        kind="REPLAY",
        job_id=previous.id if previous else None,
        status=previous.status if previous else None,
        previous_status=previous.recovery_previous_status if previous else None,
    )
    try:
        observations = read_learning_observations(session, control.source_version)
        for observation in observations:
            if observation.valid:
                response = session.get(QuizResponse, observation.response_id)
                _require_fresh_imports(session, _item_imports(session, response.item_id))
        _check_current_knowledge(session, observations)
    except QuizStorageError as error:
        return RecoveryDecision(**decision, action="WAIT", reason=error.code)
    if (
        previous
        and previous.status != "BLOCKED_BY_RECOVERY"
        and not control.recovery_required
        and previous.recovery_epoch == control.recovery_epoch
        and previous.target_source_version == control.source_version
        and previous.recovery_heads == _recovery_heads(session)
    ):
        return RecoveryDecision(**decision, action="KEEP", reason="LATEST_REPLAY_RECORDED")
    return RecoveryDecision(**decision, action="REBUILD", reason="LATEST_TARGET_REQUIRED")


def _build_plan(session, settings, client, allowed):
    control = session.get(LearningControl, 1, populate_existing=True)
    if control is None:
        raise QuizStorageError("CONTROL_NOT_INITIALIZED")
    decisions = []
    now = _now(session)
    if control.recovery_epoch is not None:
        for kind, model in (("GENERATION", QuizGenerationJob), ("GRADING", GradingJob)):
            for job in session.scalars(
                select(model).where(model.status == "BLOCKED_BY_RECOVERY").order_by(model.id)
            ):
                try:
                    if job.recovery_epoch != control.recovery_epoch:
                        raise QuizStorageError("RECOVERY_EPOCH_MISMATCH")
                    action, reason, due = (
                        _generation_decision(session, job, now, settings, client, allowed)
                        if kind == "GENERATION"
                        else _grading_decision(session, job, settings, client, allowed)
                    )
                except QuizStorageError as error:
                    action, reason, due = "WAIT", error.code, None
                decisions.append(
                    RecoveryDecision(
                        kind, job.id, job.status, job.recovery_previous_status, action, reason, due
                    )
                )
        decisions.append(_replay_decision(session, control))
    # 날짜 경계도 오래된 계획으로 승인하지 않습니다. 시각 자체는 매번 달라져 비교에 넣지 않습니다.
    fingerprint = hashlib.sha256(
        f"{session_window(now)[0]}:{_fingerprint(session)}".encode()
    ).hexdigest()
    return RecoveryPlan(
        control.recovery_epoch, control.recovery_required, tuple(decisions), fingerprint
    )


def plan_recovery(engine, settings, client=None, allowed=False):
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with Session(connection) as session, session.begin():
            session.execute(text("SET TRANSACTION READ ONLY"))
            return _build_plan(session, settings, client, allowed)


def _apply_grading(session, decision):
    job = session.get(GradingJob, decision.job_id)
    response = session.get(QuizResponse, job.response_id)
    if decision.action == "INVALIDATE":
        item = session.get(QuizItem, response.item_id)
        if item.invalidated_at is None:
            session.execute(
                update(QuizItem)
                .where(QuizItem.id == item.id)
                .values(
                    invalidated_at=_now(session),
                    invalidation_reason=item_knowledge_use(session, item.id).permanent_reason,
                )
            )
        record_invalidated_outcome(session, response.id)
    elif decision.action == "FAIL":
        # 복구 마감은 실행 점유/새 attempt를 가장하지 않고 NULL 점수의 최종 결과만 기록합니다.
        plan = _job_plan(job, response)
        _persist(
            session,
            response,
            _outcome_values(
                "subjective-grading-v1",
                "FAILED",
                None,
                "채점 결과를 확정하지 못했습니다.",
                "ATTEMPTS_EXHAUSTED",
                None,
                job=job,
                request_id=plan.request.request_id,
                epoch=job.recovery_epoch,
            ),
        )
        session.execute(
            update(GradingJob)
            .where(GradingJob.id == job.id)
            .values(status="FAILED", recovery_previous_status=None)
        )
    else:
        status = (
            "RETRY_WAIT" if job.recovery_previous_status in {"RETRY_WAIT", "RUNNING"} else "QUEUED"
        )
        session.execute(
            update(GradingJob)
            .where(GradingJob.id == job.id)
            .values(status=status, recovery_previous_status=None, next_run_at=decision.next_run_at)
        )
    refresh_response_progress(session, response.id, _now(session))


def _apply_replay(session, control, decision, *, initial_resume):
    active = session.scalar(
        select(LearningReplayJob).where(
            LearningReplayJob.status.in_(("QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY"))
        )
    )
    if decision.action == "WAIT":
        if initial_resume and active is None:
            # 재현 불가인 경우에도 재계산 필요를 잃지 않고 명시적 재검사까지 보류합니다.
            session.execute(
                insert(LearningReplayJob).values(
                    id=uuid4(),
                    status="BLOCKED_BY_RECOVERY",
                    recovery_previous_status="QUEUED",
                    target_source_version=control.source_version,
                    recovery_epoch=control.recovery_epoch,
                    next_run_at=_now(session),
                )
            )
        return
    if decision.action != "REBUILD":
        return
    due = active.next_run_at if active else _now(session)
    if active:
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == active.id)
            .values(
                status="CANCELLED",
                closed_reason="RECOVERY_SUPERSEDED",
                execution_token=None,
                lease_expires_at=None,
                recovery_previous_status=None,
            )
        )
    session.execute(
        update(LearningControl)
        .where(LearningControl.id == 1)
        .values(projection_rebuild_required=True)
    )
    session.execute(
        insert(LearningReplayJob).values(
            id=uuid4(),
            status="QUEUED",
            target_source_version=control.source_version,
            recovery_epoch=control.recovery_epoch,
            recovery_heads=_recovery_heads(session),
            next_run_at=due,
        )
    )


def resume_recovery(engine, plan, settings, client=None, allowed=False):
    with Session(engine) as session, session.begin(), session.no_autoflush:
        # 인증/복원 준비와 같은 순서입니다. 확인을 기다리는 동안 DB 잠금은 잡지 않습니다.
        session.scalar(select(AdminCredential.id).with_for_update())
        lock_knowledge_state(session)
        control = _lock_control(session)
        if _build_plan(session, settings, client, allowed) != plan:
            raise QuizStorageError("RECOVERY_PLAN_CHANGED")
        if plan.epoch is None:
            return
        day = session_window(_now(session))[0]
        for decision in plan.decisions:
            if decision.kind == "GRADING" and decision.action in {"RESUME", "FAIL", "INVALIDATE"}:
                _apply_grading(session, decision)
            elif decision.kind == "GENERATION" and decision.action in {"APPROVE", "EXPIRE"}:
                job = session.get(QuizGenerationJob, decision.job_id)
                if decision.action == "EXPIRE":
                    _store_expiration(session, session.get(DailySession, job.session_id), job)
                else:
                    budget = job.recovery_previous_status == "BLOCKED_BY_BUDGET"
                    session.execute(
                        update(QuizGenerationJob)
                        .where(QuizGenerationJob.id == job.id)
                        .values(
                            recovery_approved_at=job.recovery_approved_at or _now(session),
                            status="BLOCKED_BY_BUDGET" if budget else job.status,
                            recovery_previous_status=None
                            if budget
                            else job.recovery_previous_status,
                        )
                    )
                    if budget:
                        session.execute(
                            update(DailySession)
                            .where(DailySession.id == job.session_id)
                            .values(generation_status="BLOCKED_BY_BUDGET")
                        )
        session.execute(
            update(LearningControl).where(LearningControl.id == 1).values(recovery_required=False)
        )
        # 무효화가 등록한 이벤트가 있으면 최신 source version으로 다시 판정합니다.
        control = session.get(LearningControl, 1, populate_existing=True)
        _apply_replay(
            session,
            control,
            _replay_decision(session, control),
            initial_resume=plan.recovery_required,
        )
        if session_window(_now(session))[0] != day:
            raise QuizStorageError("RECOVERY_PLAN_CHANGED")
