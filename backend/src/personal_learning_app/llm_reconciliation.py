"""비용 증빙을 읽기 전용 계획과 대조하고 원장 잠금 안에서 한 번만 승인합니다."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from personal_learning_app.learning_models import (
    GenerationAttempt,
    GradingAttempt,
    GradingJob,
    LearningControl,
    LlmAttemptCheck,
    LlmCostEvent,
    LlmMonthCheck,
    LlmReconciliation,
    LlmRestoreWindow,
    QuizGenerationJob,
)
from personal_learning_app.llm_budget import (
    SEOUL,
    _attempt_costs,
    _lock_ledger,
    _lock_month,
    _monthly_costs,
    _open_reviews,
    _restore_pending,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now


@dataclass(frozen=True)
class PendingCost:
    attempt_id: UUID
    reserved_at: datetime
    month: date
    amount: Decimal
    review_no: int
    active: bool
    request_id: str | None
    response_id: str | None


@dataclass(frozen=True)
class CostPlan:
    epoch: UUID | None
    recovery_required: bool
    restore_pending: bool
    backup_month: date | None
    today: date
    attempts: tuple[PendingCost, ...]
    totals: tuple[tuple[date, Decimal], ...]
    event_count: int


@dataclass(frozen=True)
class CostEvidence:
    source: str
    operator: str
    evidence_hash: str
    backup_month: date | None
    attempts: dict[UUID, Decimal]
    months: dict[date, Decimal]


def _start_month(session, epoch):
    return session.scalar(
        select(func.min(LlmRestoreWindow.start_month)).where(
            LlmRestoreWindow.recovery_epoch == epoch
        )
    )


def save_restore_window(session, previous_epoch, epoch, backup_month):
    """복원 준비 중 제어 행을 잠근 상태에서 이전 미승인 기간을 이어받습니다."""
    if backup_month is not None and (
        type(backup_month) is not date
        or backup_month.day != 1
        or backup_month > _now(session).astimezone(SEOUL).date()
    ):
        raise QuizStorageError("INVALID_BACKUP_MONTH")
    if _restore_pending(session, previous_epoch):
        previous = _start_month(session, previous_epoch)
        if previous is not None and (backup_month is None or previous < backup_month):
            backup_month = previous
    if backup_month is not None:
        session.execute(
            pg_insert(LlmRestoreWindow)
            .values(recovery_epoch=epoch, start_month=backup_month)
            .on_conflict_do_nothing()
        )


def _active_attempts(session, now):
    # 복원·회수로 소유권을 잃은 STARTED와 아직 실행 중인 호출을 구분합니다.
    active = set()
    for attempt, job in ((GenerationAttempt, QuizGenerationJob), (GradingAttempt, GradingJob)):
        active.update(
            session.scalars(
                select(attempt.id)
                .join(job, job.execution_token == attempt.execution_token)
                .where(
                    attempt.status == "STARTED", job.status == "RUNNING", job.lease_expires_at > now
                )
            )
        )
    return active


def _build_plan(session):
    control = session.get(LearningControl, 1)
    now = _now(session)
    active = _active_attempts(session, now)
    reviews = dict(session.execute(_open_reviews()).all())
    costs = _attempt_costs().subquery()
    rows = session.execute(
        select(costs)
        .where(costs.c.pending | costs.c.attempt_id.in_(reviews))
        .order_by(costs.c.reserved_at, costs.c.attempt_id)
    ).all()
    identifiers = {}
    if rows:
        for event in session.scalars(
            select(LlmCostEvent).where(
                LlmCostEvent.attempt_id.in_([row.attempt_id for row in rows])
            )
        ):
            identifiers.setdefault(event.attempt_id, {}).update(
                {
                    key: event.receipt[key]
                    for key in ("request_id", "response_id")
                    if event.receipt[key]
                }
            )
    attempts = []
    for row in rows:
        ids = identifiers.get(row.attempt_id, {})
        attempts.append(
            PendingCost(
                row.attempt_id,
                row.reserved_at.astimezone(SEOUL),
                row.month,
                row.amount,
                reviews.get(row.attempt_id, 0),
                row.attempt_id in active,
                ids.get("request_id"),
                ids.get("response_id"),
            )
        )
    totals = _monthly_costs().subquery()
    pending = _restore_pending(session, control.recovery_epoch)
    return CostPlan(
        control.recovery_epoch,
        control.recovery_required,
        pending,
        _start_month(session, control.recovery_epoch) if pending else None,
        now.astimezone(SEOUL).date(),
        tuple(attempts),
        tuple(
            (r.month, r.amount) for r in session.execute(select(totals).order_by(totals.c.month))
        ),
        session.scalar(select(func.count()).select_from(LlmCostEvent)),
    )


def plan_costs(engine) -> CostPlan:
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with Session(connection) as session, session.begin():
            session.execute(text("SET TRANSACTION READ ONLY"))
            return _build_plan(session)


def required_months(plan: CostPlan, backup_month: date | None) -> list[date]:
    if not plan.restore_pending:
        if backup_month is not None:
            raise QuizStorageError("UNEXPECTED_BACKUP_MONTH")
        return []
    current = plan.today.replace(day=1)
    if backup_month is None or backup_month != plan.backup_month or backup_month > current:
        raise QuizStorageError("INVALID_BACKUP_MONTH")
    months = {item.month for item in plan.attempts}
    month = backup_month
    while month <= current:
        months.add(month)
        month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    return sorted(months)


def _valid_amount(value):
    return (
        type(value) is Decimal
        and value.is_finite()
        and 0 <= value < 10**11
        and value.as_tuple().exponent >= -9
    )


def preview_costs(plan: CostPlan, evidence: CostEvidence) -> dict[date, Decimal]:
    """시도별 변경을 반영한 뒤 월별로 별도 조정할 차액을 반환합니다."""
    if plan.recovery_required or any(item.active for item in plan.attempts):
        raise QuizStorageError("COST_RECONCILIATION_BUSY")
    if not plan.restore_pending and not plan.attempts:
        raise QuizStorageError("NOTHING_TO_RECONCILE")
    months = required_months(plan, evidence.backup_month)
    if (
        evidence.source not in ("PROJECT", "KEY")
        or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", evidence.operator)
        or not re.fullmatch(r"[0-9a-f]{64}", evidence.evidence_hash)
        or set(evidence.attempts) != {item.attempt_id for item in plan.attempts}
        or set(evidence.months) != set(months)
        or not all(_valid_amount(value) for value in evidence.attempts.values())
        or not all(_valid_amount(value) for value in evidence.months.values())
    ):
        raise QuizStorageError("INVALID_COST_EVIDENCE")
    known = dict(plan.totals)
    for item in plan.attempts:
        known[item.month] += evidence.attempts[item.attempt_id] - item.amount
    adjustments = {}
    for month in months:
        delta = evidence.months[month] - known.get(month, 0)
        if delta < 0:
            raise QuizStorageError("COST_TOTAL_MISMATCH")
        adjustments[month] = delta
    return adjustments


def confirm_costs(engine, plan: CostPlan, evidence: CostEvidence) -> UUID:
    with Session(engine) as session, session.begin():
        _lock_ledger(session)
        if _build_plan(session) != plan:
            raise QuizStorageError("COST_PLAN_CHANGED")
        adjustments = preview_costs(plan, evidence)
        if session.scalar(
            select(LlmReconciliation.id).where(
                LlmReconciliation.evidence_hash == evidence.evidence_hash
            )
        ):
            raise QuizStorageError("DUPLICATE_EVIDENCE")
        for month in sorted(set(adjustments) | {item.month for item in plan.attempts}):
            _lock_month(session, month)
        confirmation = uuid4()
        now = _now(session)
        if now.astimezone(SEOUL).date() != plan.today:
            raise QuizStorageError("COST_PLAN_CHANGED")
        session.execute(
            insert(LlmReconciliation).values(
                id=confirmation,
                recovery_epoch=plan.epoch if plan.restore_pending else None,
                backup_month=evidence.backup_month,
                source=evidence.source,
                operator=evidence.operator,
                evidence_hash=evidence.evidence_hash,
                confirmed_at=now,
            )
        )
        if plan.attempts:
            session.execute(
                insert(LlmAttemptCheck),
                [
                    dict(
                        attempt_id=item.attempt_id,
                        review_no=item.review_no,
                        reconciliation_id=confirmation,
                        previous_usd=item.amount,
                        amount_usd=evidence.attempts[item.attempt_id],
                    )
                    for item in plan.attempts
                ],
            )
        if adjustments:
            session.execute(
                insert(LlmMonthCheck),
                [
                    dict(
                        reconciliation_id=confirmation,
                        month=month,
                        known_usd=evidence.months[month] - delta,
                        verified_usd=evidence.months[month],
                    )
                    for month, delta in adjustments.items()
                ],
            )
        return confirmation
