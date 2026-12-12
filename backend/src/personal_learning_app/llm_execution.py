"""작업별 고정 설정과 토큰 계산, 유료 호출 및 비용 대조의 공통 경계입니다."""

import asyncio
from hashlib import sha256

from pydantic import ValidationError
from sqlalchemy import insert, update
from sqlalchemy.orm import Session

from personal_learning_app import llm_budget, openai_request
from personal_learning_app.learning_llm import GenerationResult, GradingResult, LearningLlmError
from personal_learning_app.learning_models import LlmInputCount, LlmPolicy
from personal_learning_app.llm_budget import (
    SEOUL,
    committed_cost,
    reconciliation_required,
    record_cost,
    reserve_call,
)
from personal_learning_app.llm_costs import reservation_amount
from personal_learning_app.openai_client import (
    OpenAILearningLlmClient,
    count_input,
    execution_approved,
    openai_api_key,
)
from personal_learning_app.openai_request import (
    InputCount,
    OpenAIExecution,
    OpenAIPolicy,
    input_count_body,
)
from personal_learning_app.openai_response import OpenAIAttempt, OpenAIError
from personal_learning_app.quiz_storage import QuizStorageError, _now


def configured_execution(session, purpose):
    row = session.get(LlmPolicy, purpose, populate_existing=True)
    try:
        policy = OpenAIPolicy.model_validate(row, from_attributes=True)
        return OpenAIExecution(
            policy=policy,
            price=openai_request.PRICES[policy.model],
            schema_version="learning-output-v1",
            adapter_version="responses-v1",
        )
    except ValidationError, KeyError:
        raise QuizStorageError("NOT_CONFIGURED") from None


def require_enabled(execution):
    if (
        not execution_approved()
        or not openai_api_key()
        or openai_request.PRICES.get(execution.policy.model) != execution.price
    ):
        raise QuizStorageError("NOT_CONFIGURED")


def check_budget(session, control, execution, request_id=None):
    require_enabled(execution)
    if reconciliation_required(session, control):
        raise QuizStorageError("COST_RECONCILIATION_REQUIRED")
    row = session.get(LlmInputCount, request_id) if request_id else None
    # GET에서는 외부 계산을 하지 않습니다. 계산 전에는 최소 예약액만 확인합니다.
    required = reservation_amount(execution, row.tokens if row and row.tokens else 1)
    month = _now(session).astimezone(SEOUL).date().replace(day=1)
    if committed_cost(session, month) + required > llm_budget.MONTHLY_LIMIT:
        raise QuizStorageError("BUDGET_UNAVAILABLE")


def prepare_count(session, control, execution, request):
    """작업 잠금 안에서 송신 의도를 먼저 저장합니다. 유실된 계산은 다시 보내지 않습니다."""
    row = session.get(LlmInputCount, request.request_id)
    if row is not None and row.tokens is None:
        raise LearningLlmError("INVALID_OUTPUT")
    check_budget(session, control, execution, request.request_id)
    body = input_count_body(execution.policy, request)
    digest = sha256(body).hexdigest()
    if row is not None:
        if row.body_hash != digest:
            raise LearningLlmError("INVALID_OUTPUT")
        return InputCount(body_hash=digest, tokens=row.tokens)
    session.execute(insert(LlmInputCount).values(request_id=request.request_id, body_hash=digest))
    return body


def _save_count(engine, request_id, count):
    with engine.begin() as connection:
        connection.execute(
            update(LlmInputCount)
            .where(
                LlmInputCount.request_id == request_id,
                LlmInputCount.body_hash == count.body_hash,
                LlmInputCount.tokens.is_(None),
            )
            .values(tokens=count.tokens)
            .returning(LlmInputCount.request_id)
        ).scalar_one()


async def resolve_count(engine, request_id, prepared):
    if isinstance(prepared, InputCount):
        return prepared
    count = await count_input(prepared)
    await asyncio.to_thread(_save_count, engine, request_id, count)
    return count


def reserve_execution(session, execution, attempt_id, count):
    require_enabled(execution)
    call = reserve_call(session, attempt_id, execution.policy, count)
    if call is None:
        raise QuizStorageError("RESERVATION_CONFLICT")
    return call


def _settle(engine, attempt_id, receipt, error_code):
    # 소유권 교체·무효화·마감 실패가 비용 정산까지 롤백하지 않게 분리합니다.
    with Session(engine) as session, session.begin():
        record_cost(session, attempt_id, receipt, error_code=error_code)


async def execute_reserved(engine, attempt_id, call, request):
    client = OpenAILearningLlmClient(call)
    try:
        if request.purpose == "QUIZ_GENERATION":
            result = await client.generate_quiz(request)
            value = GenerationResult(
                items=result.items, failures=result.failures, usage=result.usage
            )
        else:
            result = await client.grade_subjective(request)
            value = GradingResult(output=result.output, usage=result.usage)
        receipt, code = result.attempt, None
    except LearningLlmError as error:
        receipt = error.attempt if isinstance(error, OpenAIError) else OpenAIAttempt()
        value, code = error, error.code
    await asyncio.to_thread(_settle, engine, attempt_id, receipt, code)
    return value
