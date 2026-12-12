from decimal import Decimal

import pytest
from test_openai_client import LUNA, SOL, document, quiz, snapshot

from personal_learning_app.llm_costs import CostDecision, assess_cost, maximum_cost
from personal_learning_app.openai_response import OpenAIAttempt, _usage


def attempt(**changes):
    values = dict(
        model=SOL,
        service_tier="default",
        usage=_usage(document()["usage"]),
        cost_unconfirmed=False,
    )
    return OpenAIAttempt(**(values | changes))


@pytest.mark.parametrize(
    "model,reserved,settled", [(SOL, "0.060", "0.0261"), (LUNA, "0.003", "0.00131")]
)
def test_reserve_largest_rate_and_count_cached_and_reasoning_tokens_once(model, reserved, settled):
    call = snapshot(quiz(), model)
    call = call.model_copy(
        update={"policy": call.policy.model_copy(update={"max_output_tokens": 4000})}
    )
    assert maximum_cost(call) == Decimal(reserved)
    assert assess_cost(call, attempt(model=model)) == CostDecision("SETTLED", Decimal(settled))


def test_no_display_rounding_for_one_cache_write():
    raw = dict(
        input_tokens=1,
        output_tokens=0,
        input_tokens_details=dict(cached_tokens=0, cache_write_tokens=1),
    )
    result = assess_cost(snapshot(quiz()), attempt(model=LUNA, usage=_usage(raw)))
    assert result == CostDecision("SETTLED", Decimal("0.000000125"))


@pytest.mark.parametrize(
    "change",
    [
        {"cost_unconfirmed": True},
        {"usage": None},
        {"model": None},
        {"service_tier": None},
        {"cached_tokens": 4001},
        {"cache_write_tokens": None},
        {"ttl_30m_tokens": 1999},
        {"total_tokens": 7499},
        {"reasoning_tokens": 1501},
        {"consistent": False},
    ],
)
def test_incomplete_or_contradictory_usage_keeps_reservation(change):
    if not change.keys() <= OpenAIAttempt.model_fields.keys():
        change = {"usage": attempt().usage.model_copy(update=change)}
    assert assess_cost(snapshot(quiz(), SOL), attempt(**change)) == CostDecision("UNCONFIRMED")


@pytest.mark.parametrize(
    "change",
    [
        {"model": LUNA},
        {"service_tier": "priority"},
        {"usage": attempt().usage.model_copy(update={"ttl_12h_tokens": 1})},
        {"usage": _usage(document()["usage"] | {"input_tokens": 8001})},
        {"usage": _usage(document()["usage"] | {"output_tokens": 4097})},
        {"usage": _usage({"input_tokens": 8001})},
        {"usage": _usage({"output_tokens": 4097})},
    ],
)
def test_price_or_bound_anomaly_requires_review_even_if_usage_unconfirmed(change):
    value = attempt(cost_unconfirmed=True, **change)
    assert assess_cost(snapshot(quiz(), SOL), value) == CostDecision("REVIEW")
