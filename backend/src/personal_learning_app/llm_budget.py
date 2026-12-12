"""호출자의 명시적 트랜잭션 안에서 비용만 기록합니다. 송신 권한은 부여하지 않습니다."""

import json
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import get_args
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, text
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
    LlmBudgetMonth,
    LlmCostEvent,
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


def committed_cost(session: Session, month: date) -> Decimal:
    """해당 월 1일을 기준으로 확정액과 아직 점유 중인 예약을 한 번씩 합산합니다."""
    if month.day != 1:
        raise ValueError("Expected month start")
    with session.no_autoflush:
        return session.scalar(
            select(
                func.coalesce(
                    func.sum(func.coalesce(LlmCostEvent.amount_usd, LlmReservation.reserved_usd)), 0
                )
            )
            .select_from(LlmReservation)
            .outerjoin(
                LlmCostEvent,
                and_(
                    LlmCostEvent.attempt_id == LlmReservation.attempt_id,
                    LlmCostEvent.status == "SETTLED",
                ),
            )
            .where(LlmReservation.month == month)
        )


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
        if control.recovery_required or control.recovery_epoch is not None:
            raise QuizStorageError("COST_RECONCILIATION_REQUIRED")
        if session.scalar(
            select(LlmCostEvent.attempt_id).where(LlmCostEvent.status == "REVIEW").limit(1)
        ):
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
        for event in events:
            if event.status == decision.status:
                if event.receipt != data or event.error_code != error_code:
                    raise QuizStorageError("SETTLEMENT_CONFLICT")
                return CostDecision(event.status, event.amount_usd)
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
                amount_usd=decision.amount,
                receipt=data,
                error_code=error_code,
                recorded_at=_now(session),
            )
        )
        return decision
