"""OpenAI 시도별 최대 예약액과 확정 가능한 금액을 USD로 계산합니다."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from personal_learning_app.openai_request import OpenAICall, OpenAIExecution
from personal_learning_app.openai_response import OpenAIAttempt

MONTHLY_LIMIT = Decimal("10")
MILLION = Decimal("1000000")


@dataclass(frozen=True)
class CostDecision:
    status: Literal["UNCONFIRMED", "SETTLED", "REVIEW"]
    amount: Decimal | None = None


def maximum_cost(call: OpenAICall) -> Decimal:
    return reservation_amount(call, call.input_token_bound)


def reservation_amount(call: OpenAIExecution, tokens: int) -> Decimal:
    price = call.price
    rate = max(price.input, price.cache_read, price.cache_write_30m)
    return (tokens * rate + call.policy.max_output_tokens * price.output) / MILLION


def assess_cost(call: OpenAICall, attempt: OpenAIAttempt) -> CostDecision:
    usage = attempt.usage
    totals = usage.totals if usage else None
    # 응답 자체가 없으면 미확정입니다. 명시적인 조건 위반은 후속 호출도 차단합니다.
    if (
        attempt.model not in (None, call.policy.model)
        or attempt.service_tier not in (None, "default")
        or (usage and usage.ttl_12h_tokens not in (None, 0))
        or (
            usage and usage.input_tokens is not None and usage.input_tokens > call.input_token_bound
        )
        or (
            usage
            and usage.output_tokens is not None
            and usage.output_tokens > call.policy.max_output_tokens
        )
    ):
        return CostDecision("REVIEW")
    if (
        attempt.cost_unconfirmed
        or attempt.model is None
        or attempt.service_tier is None
        or not usage
        or not usage.consistent
        or not totals
    ):
        return CostDecision("UNCONFIRMED")

    reads, writes = usage.cached_tokens, usage.cache_write_tokens
    inputs, outputs = totals.input_tokens, totals.output_tokens
    if (
        reads is None
        or writes is None
        or min(reads, writes, inputs, outputs) < 0
        or reads + writes > inputs
        or usage.total_tokens not in (None, inputs + outputs)
        or (usage.reasoning_tokens is not None and not 0 <= usage.reasoning_tokens <= outputs)
        or (usage.ttl_30m_tokens, usage.ttl_12h_tokens) not in ((None, None), (writes, 0))
    ):
        return CostDecision("UNCONFIRMED")

    price = call.price
    amount = (
        (inputs - reads - writes) * price.input
        + reads * price.cache_read
        + writes * price.cache_write_30m
        + outputs * price.output
    ) / MILLION
    return CostDecision("SETTLED", amount)
