"""호출자의 명시적 트랜잭션 안에서 비용만 기록합니다. 송신 권한은 부여하지 않습니다."""

import json
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import get_args
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, and_, func, or_, select, text, true, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_llm import (
    FailureCode,
    QuizGenerationRequest,
    SubjectiveGradingRequest,
)
from personal_learning_app.learning_models import (
    GenerationAttempt,
    GenerationRequest,
    GradingAttempt,
    GradingJob,
    LlmAttemptCheck,
    LlmBudgetMonth,
    LlmCostEvent,
    LlmMonthCheck,
    LlmReconciliation,
    LlmReservation,
    QuizGenerationJob,
)
from personal_learning_app.llm_costs import MONTHLY_LIMIT, CostDecision, assess_cost, maximum_cost
from personal_learning_app.openai_request import (
    InputCount,
    OpenAICall,
    OpenAIPolicy,
    freeze_call,
    input_count_body,
)
from personal_learning_app.openai_response import OpenAIAttempt, _identifier
from personal_learning_app.quiz_item_storage import _check_execution
from personal_learning_app.quiz_storage import QuizStorageError, _lock_control, _now

SEOUL = ZoneInfo("Asia/Seoul")


def _attempt_costs(*, details=False):
    key = LlmReservation.attempt_id
    # 0은 미확정 대조, 양수는 해당 회차까지 검토한 금액입니다.
    latest = (
        select(LlmAttemptCheck.amount_usd)
        .where(LlmAttemptCheck.attempt_id == key)
        .order_by(LlmAttemptCheck.review_no.desc())
        .limit(1)
        .lateral()
    )
    # 정산 전에도 응답에 남은 토큰 수를 표시합니다. 늦은 정산이 오면 같은 시도는 한 번만 셉니다.
    partial = (
        select(LlmCostEvent.receipt)
        .where(LlmCostEvent.attempt_id == key, LlmCostEvent.status == "UNCONFIRMED")
        .correlate(LlmReservation)
        .scalar_subquery()
    )
    extra = (
        (
            LlmReservation.reserved_usd,
            LlmReservation.call_snapshot,
            func.coalesce(LlmCostEvent.receipt, partial).label("receipt"),
            LlmCostEvent.amount_usd.label("settled"),
            latest.c.amount_usd.label("checked"),
        )
        if details
        else ()
    )
    return (
        select(
            key,
            LlmReservation.month,
            LlmReservation.reserved_at,
            *extra,
            func.coalesce(
                latest.c.amount_usd, LlmCostEvent.amount_usd, LlmReservation.reserved_usd
            ).label("amount"),
            (latest.c.amount_usd.is_(None) & LlmCostEvent.amount_usd.is_(None)).label("pending"),
        )
        .select_from(LlmReservation)
        .outerjoin(
            LlmCostEvent, and_(LlmCostEvent.attempt_id == key, LlmCostEvent.status == "SETTLED")
        )
        .outerjoin(latest, true())
    )


def _monthly_costs():
    # 시도와 여러 차례의 월별 조정을 직접 조인하면 금액이 중복됩니다.
    attempts = _attempt_costs().subquery()
    entries = union_all(
        select(attempts.c.month, attempts.c.amount),
        select(LlmMonthCheck.month, LlmMonthCheck.verified_usd - LlmMonthCheck.known_usd),
    ).subquery()
    return select(entries.c.month, func.sum(entries.c.amount).label("amount")).group_by(
        entries.c.month
    )


def committed_cost(session: Session, month: date) -> Decimal:
    """시도별 비용에 백업에 없는 월별 차액만 합산합니다."""
    if month.day != 1:
        raise ValueError("Expected month start")
    totals = _monthly_costs().subquery()
    with session.no_autoflush:
        amount = session.scalar(select(totals.c.amount).where(totals.c.month == month))
        return Decimal(0) if amount is None else amount


def _restore_pending(session, epoch):
    return (
        epoch is not None
        and session.scalar(
            select(LlmReconciliation.id).where(LlmReconciliation.recovery_epoch == epoch)
        )
        is None
    )


def _open_reviews():
    return (
        select(LlmCostEvent.attempt_id, func.max(LlmCostEvent.occurrence))
        .where(
            LlmCostEvent.status == "REVIEW",
            ~select(LlmAttemptCheck.attempt_id)
            .where(
                LlmAttemptCheck.attempt_id == LlmCostEvent.attempt_id,
                LlmAttemptCheck.review_no >= LlmCostEvent.occurrence,
            )
            .exists(),
        )
        .group_by(LlmCostEvent.attempt_id)
    )


def reconciliation_required(session, control):
    return (
        control.recovery_required
        or _restore_pending(session, control.recovery_epoch)
        or session.scalar(_open_reviews().limit(1)) is not None
    )


def budget_view(session, control, month=None):
    month = month or _now(session).astimezone(SEOUL).date().replace(day=1)
    total = committed_cost(session, month)
    attempts = _attempt_costs().subquery()
    pending = session.scalar(
        select(func.sum(attempts.c.amount)).where(attempts.c.month == month, attempts.c.pending)
    ) or Decimal(0)
    return {
        "month": month.strftime("%Y-%m"),
        "limit_usd": str(MONTHLY_LIMIT),
        "settled_usd": format(total - pending, "f"),
        "reserved_usd": format(pending, "f"),
        "remaining_usd": format(max(Decimal(0), MONTHLY_LIMIT - total), "f"),
        "reconciliation_required": reconciliation_required(session, control),
    }


def usage_view(session, control, month, page):
    current = _now(session).astimezone(SEOUL).date().replace(day=1)
    month = month or current
    budget = budget_view(session, control, month)
    ledger = _attempt_costs(details=True).where(LlmReservation.month == month).subquery()
    rows = ledger.c
    policy = rows.call_snapshot["policy"]
    usage = rows.receipt["usage"]
    day = func.date(func.timezone("Asia/Seoul", rows.reserved_at)).label("day")
    purpose = policy["purpose"].astext.label("purpose")
    model = policy["model"].astext.label("model")
    groups = session.execute(
        select(
            day,
            purpose,
            model,
            func.count().label("count"),
            func.sum(rows.amount).label("amount"),
            func.sum(rows.amount).filter(rows.pending).label("pending"),
            func.sum(usage["input_tokens"].as_integer()).label("inputs"),
            func.sum(usage["output_tokens"].as_integer()).label("outputs"),
        )
        .group_by(day, purpose, model)
        .order_by(day.desc(), purpose, model)
    ).all()
    last = (
        select(
            LlmCostEvent.receipt["http_status"].as_integer().label("http_status"),
            LlmCostEvent.error_code,
        )
        .where(LlmCostEvent.attempt_id == rows.attempt_id)
        .order_by(
            LlmCostEvent.recorded_at.desc(), LlmCostEvent.occurrence.desc(), LlmCostEvent.status
        )
        .limit(1)
        .lateral()
    )
    reviews = _open_reviews().subquery()
    size = 20
    attempts = session.execute(
        select(
            rows.attempt_id,
            rows.reserved_at,
            purpose,
            model,
            last.c.http_status,
            last.c.error_code,
            rows.attempt_id.in_(select(reviews.c.attempt_id)).label("review_required"),
            rows.call_snapshot["input_token_bound"].as_integer().label("counted_input"),
            *(
                usage[name].astext.cast(BigInteger).label(name)
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "cached_tokens",
                    "cache_write_tokens",
                    "reasoning_tokens",
                )
            ),
            rows.reserved_usd,
            rows.amount.label("amount_usd"),
            rows.checked.is_not(None).label("checked"),
            rows.settled.label("settled_usd"),
        )
        .select_from(ledger)
        .outerjoin(last, true())
        .order_by(rows.reserved_at.desc(), rows.attempt_id)
        .offset((page - 1) * size)
        .limit(size)
    ).mappings()
    # 월 조정액은 개별 시도와 연결되지 않으며 확정액에 이미 포함되어 있습니다.
    adjustment = (
        Decimal(budget["settled_usd"])
        + Decimal(budget["reserved_usd"])
        - sum(group.amount for group in groups)
    )
    return {
        "budget": budget,
        "current_month": current.strftime("%Y-%m"),
        "adjustment_usd": format(adjustment, "f"),
        "count": sum(group.count for group in groups),
        "page_size": size,
        "groups": [
            {
                "day": g.day,
                "purpose": g.purpose,
                "model": g.model,
                "count": g.count,
                "amount_usd": format(g.amount, "f"),
                "pending_usd": format(g.pending or 0, "f"),
                "input_tokens": g.inputs,
                "output_tokens": g.outputs,
            }
            for g in groups
        ],
        "attempts": [_usage_attempt(dict(row)) for row in attempts],
    }


def _usage_attempt(row):
    checked = row.pop("checked")
    settled = row["settled_usd"] is not None
    row["source"] = "CHECKED" if checked else "SETTLED" if settled else "PENDING"
    for name in ("reserved_usd", "amount_usd", "settled_usd"):
        if row[name] is not None:
            row[name] = format(row[name], "f")
    return row


def _lock_ledger(session):
    require_transaction(session)
    # 잠금 대기 후 직전 트랜잭션의 예약과 모든 월의 과금 이상을 다시 읽어야 합니다.
    if session.scalar(text("SHOW transaction_isolation")) != "read committed":
        raise QuizStorageError("BUDGET_ISOLATION_REQUIRED")
    return _lock_control(session)


def _lock_month(session, month):
    session.execute(insert(LlmBudgetMonth).values(month=month).on_conflict_do_nothing())
    session.execute(
        select(LlmBudgetMonth.month).where(LlmBudgetMonth.month == month).with_for_update()
    ).scalar_one()


def _attempt_input(session, attempt_id, generation):
    model = GenerationAttempt if generation else GradingAttempt
    # 이미 커밋된 대역 시도나 과거 STARTED에 사후 예약을 붙이지 않습니다.
    attempt = session.scalar(
        select(model)
        .where(model.id == attempt_id, text("xmin = pg_current_xact_id()::xid"))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if attempt is None or attempt.status != "STARTED":
        raise QuizStorageError("NEW_ATTEMPT_REQUIRED")
    if generation:
        row = session.get(GenerationRequest, attempt.request_id)
        job = session.get(QuizGenerationJob, row.job_id, populate_existing=True)
        request = QuizGenerationRequest.model_validate_json(json.dumps(row.input_snapshot))
        digest = row.input_hash
    else:
        job = session.get(GradingJob, attempt.job_id, populate_existing=True)
        request = SubjectiveGradingRequest.model_validate_json(
            json.dumps(job.input_snapshot["request"])
        )
        digest = attempt.input_hash
    return attempt, job, request, digest


def reserve_call(
    session: Session, attempt_id: UUID, policy: OpenAIPolicy, count: InputCount
) -> OpenAICall | None:
    """시도 INSERT와 같은 트랜잭션에서 실행합니다. 중복이면 None, 거부 시 전체 rollback합니다."""
    with session.no_autoflush:
        control = _lock_ledger(session)
        existing = session.get(LlmReservation, attempt_id, populate_existing=True)
        if existing is not None:
            previous = OpenAICall.model_validate_json(json.dumps(existing.call_snapshot))
            if (
                previous.policy != policy
                or existing.count_hash != count.body_hash
                or previous.input_token_bound != count.tokens
            ):
                raise QuizStorageError("RESERVATION_CONFLICT")
            return None
        if reconciliation_required(session, control):
            raise QuizStorageError("COST_RECONCILIATION_REQUIRED")

        generation = policy.purpose == "QUIZ_GENERATION"
        attempt, job, request, digest = _attempt_input(session, attempt_id, generation)
        if sha256(input_count_body(policy, request)).hexdigest() != count.body_hash:
            raise QuizStorageError("INPUT_COUNT_MISMATCH")
        call = freeze_call(policy, request, input_token_bound=count.tokens)
        if call.request_id != attempt.request_id or call.input_hash != digest:
            raise QuizStorageError("RESERVATION_CONFLICT")
        snapshot = call.model_dump(mode="json")
        if attempt.attempt_no > 1:
            # 이전 대역 시도에 비용을 소급하거나, 재시도에서 설정을 교체할 수 없습니다.
            model = type(attempt)
            prior = session.execute(
                select(LlmReservation.call_snapshot, LlmReservation.count_hash)
                .join(model, model.id == LlmReservation.attempt_id)
                .where(
                    model.request_id == attempt.request_id,
                    model.attempt_no == attempt.attempt_no - 1,
                )
            ).one_or_none()
            if prior is None or prior != (snapshot, count.body_hash):
                raise QuizStorageError("RESERVATION_CONFLICT")

        now = _now(session)
        month = now.astimezone(SEOUL).date().replace(day=1)
        _lock_month(session, month)
        amount = maximum_cost(call)
        if committed_cost(session, month) + amount > MONTHLY_LIMIT:
            raise QuizStorageError("BUDGET_UNAVAILABLE")
        session.execute(
            insert(LlmReservation).values(
                attempt_id=attempt_id,
                generation_attempt_id=attempt_id if generation else None,
                grading_attempt_id=None if generation else attempt_id,
                month=month,
                reserved_at=now,
                reserved_usd=amount,
                call_snapshot=snapshot,
                count_hash=count.body_hash,
            )
        )
        _check_execution(session, control, job, attempt.execution_token, attempt.recovery_epoch)
        return call


def _can_complete(previous, current):
    for key in ("model", "service_tier"):
        if previous[key] is not None and previous[key] != current[key]:
            return False
    # 누락된 사용량은 보완할 수 있지만 이미 받은 수량을 다른 값으로 바꾸지는 않습니다.
    prior_usage = previous["usage"] or {}
    usage = current["usage"] or {}
    return all(
        value is None or key == "consistent" or value == usage.get(key)
        for key, value in prior_usage.items()
    )


def record_cost(
    session: Session,
    attempt_id: UUID,
    receipt: OpenAIAttempt,
    *,
    error_code: FailureCode | None = None,
) -> CostDecision:
    """늦은 응답도 원래 예약에만 기록하며 작업 결과나 현재 실행 소유권을 변경하지 않습니다."""
    with session.no_autoflush:
        _lock_ledger(session)
        reservation = session.get(LlmReservation, attempt_id, populate_existing=True)
        if reservation is None:
            raise QuizStorageError("RESERVATION_NOT_FOUND")
        _lock_month(session, reservation.month)
        call = OpenAICall.model_validate_json(json.dumps(reservation.call_snapshot))
        receipt = OpenAIAttempt.model_validate(receipt.model_dump())
        if (
            error_code is not None
            and error_code not in get_args(FailureCode)
            or any(
                value is not None and _identifier(value) is None
                for value in (
                    receipt.model,
                    receipt.service_tier,
                    receipt.request_id,
                    receipt.response_id,
                )
            )
        ):
            raise QuizStorageError("INVALID_COST_METADATA")
        decision = assess_cost(call, receipt)
        data = receipt.model_dump(mode="json")
        identifiers = ("request_id", "response_id")
        # 제어 행을 잠근 동안 다른 시도가 같은 제공자 응답으로 예약을 해제하지 못하게 합니다.
        matches = [
            LlmCostEvent.receipt[key].astext == data[key]
            for key in identifiers
            if data[key] is not None
        ]
        if matches and session.scalar(
            select(LlmCostEvent.attempt_id)
            .where(LlmCostEvent.attempt_id != attempt_id, or_(*matches))
            .limit(1)
        ):
            raise QuizStorageError("SETTLEMENT_CONFLICT")
        events = session.scalars(
            select(LlmCostEvent).where(LlmCostEvent.attempt_id == attempt_id)
        ).all()
        # 과거 응답 재전송은 이후 대조액이 달라졌어도 원래 판정을 반환합니다.
        for event in events:
            if event.receipt == data and event.error_code == error_code:
                return CostDecision(event.status, event.amount_usd)
        if decision.status == "SETTLED":
            manual = session.scalar(
                select(LlmAttemptCheck.amount_usd)
                .where(LlmAttemptCheck.attempt_id == attempt_id)
                .order_by(LlmAttemptCheck.review_no.desc())
                .limit(1)
            )
            if manual is not None and decision.amount != manual:
                decision = CostDecision("REVIEW")
        occurrence = 1
        if decision.status == "REVIEW":
            # 추가 과금 이상도 같은 제어 행 잠금 아래에서 순서대로 기록합니다.
            occurrence += max((e.occurrence for e in events if e.status == "REVIEW"), default=0)
        elif any(event.status == decision.status for event in events):
            raise QuizStorageError("SETTLEMENT_CONFLICT")
        for event in events:
            if any(
                event.receipt[key] is not None and event.receipt[key] != data[key]
                for key in identifiers
                if decision.status != "REVIEW" or data[key] is not None
            ):
                raise QuizStorageError("SETTLEMENT_CONFLICT")
            # 동일 호출의 뒤늦은 과금 이상은 기존 확정액을 바꾸지 않고 별도 기록합니다.
            if decision.status != "REVIEW" and (
                event.status != "UNCONFIRMED" or not _can_complete(event.receipt, data)
            ):
                raise QuizStorageError("SETTLEMENT_CONFLICT")
        session.execute(
            insert(LlmCostEvent).values(
                attempt_id=attempt_id,
                status=decision.status,
                occurrence=occurrence,
                amount_usd=decision.amount,
                receipt=data,
                error_code=error_code,
                recorded_at=_now(session),
            )
        )
        return decision
