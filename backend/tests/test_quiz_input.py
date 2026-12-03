import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from learning_llm_helpers import context, slot
from pydantic import ValidationError
from quiz_helpers import generation_plan
from sqlalchemy.orm import Session

from personal_learning_app.learning_llm import ClaimContext
from personal_learning_app.learning_models import DailySession
from personal_learning_app.quiz import MAX_GENERATION_PLAN_BYTES, GenerationPlan, session_window
from personal_learning_app.quiz_storage import register_today_generation

NOW = datetime(2026, 12, 3, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "now,day,deadline",
    [
        (
            datetime(2026, 12, 2, 14, 59, 59, 999999, tzinfo=UTC),
            "2026-12-02",
            "2026-12-02T15:00:00+00:00",
        ),
        (datetime(2026, 12, 2, 15, tzinfo=UTC), "2026-12-03", "2026-12-03T15:00:00+00:00"),
        (datetime(2028, 2, 28, 15, tzinfo=UTC), "2028-02-29", "2028-02-29T15:00:00+00:00"),
        (datetime(2026, 12, 31, 15, tzinfo=UTC), "2027-01-01", "2027-01-01T15:00:00+00:00"),
    ],
)
def test_seoul_window_uses_next_midnight_in_utc(now, day, deadline):
    selected, end = session_window(now)
    assert selected.isoformat() == day
    assert end.isoformat() == deadline


def test_window_rejects_naive_timestamp():
    with pytest.raises(ValueError, match="Aware"):
        session_window(datetime(2026, 12, 3))


def test_plan_round_trips_preserves_all_inputs_and_does_not_limit_daily_count_to_batch_size():
    plan = generation_plan(NOW, count=5)
    restored = GenerationPlan.model_validate_json(plan.model_dump_json())
    assert restored == plan
    assert len(plan.slots) == 5
    assert plan.parameters.algorithm_version == "simple-learning-v1"
    assert restored.slots[0].claims == plan.slots[0].claims
    with pytest.raises(ValidationError, match="frozen"):
        plan.prompt_version = "other"


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"schema_version": 2},
        {"execution_backend": "OPENAI"},
        {"slots": []},
        {"selected_at": "2026-12-03T00:00:00"},
        {"api_key": "fake-private-marker"},
    ],
)
def test_plan_rejects_unknown_versions_backend_unsafe_time_and_fields(change):
    values = generation_plan(NOW).model_dump(mode="json") | change
    with pytest.raises(ValidationError):
        GenerationPlan.model_validate_json(json.dumps(values))


@pytest.mark.parametrize("kind", ["slot", "unit", "parameters"])
def test_plan_rejects_duplicate_identity_and_changed_historical_parameters(kind):
    value = generation_plan(NOW, count=2).model_dump(mode="json")
    if kind == "slot":
        value["slots"][1]["slot_no"] = 1
    elif kind == "unit":
        value["slots"][1] = value["slots"][0] | {"slot_no": 2}
    else:
        value["parameters"]["mastery_rate"] = 0.2
    with pytest.raises(ValidationError):
        GenerationPlan.model_validate_json(json.dumps(value))


def test_plan_normalizes_aware_selection_time_to_utc():
    value = generation_plan(NOW.astimezone(timezone(timedelta(hours=9))))
    assert value.selected_at == NOW and value.selected_at.tzinfo == UTC


def test_plan_rejects_snapshot_over_utf8_limit():
    original = context()
    data = original.claim.model_dump(mode="json")
    item = data["verification"]["evidence"][0]
    data["verification"]["evidence"] = [
        item | {"evidence_id": f"evidence:{n}", "excerpt": "가" * 16384} for n in range(22)
    ]
    expanded = ClaimContext.model_validate(
        {"vault_id": original.vault_id, "import_id": original.import_id, "claim": data}
    )
    planned = slot().model_copy(update={"claims": (expanded,)})
    assert len(planned.model_dump_json().encode()) > MAX_GENERATION_PLAN_BYTES
    with pytest.raises(ValidationError, match="plan too large"):
        GenerationPlan(
            **(
                generation_plan(NOW).model_dump(exclude={"slots", "parameters", "selected_at"})
                | {
                    "slots": (planned,),
                    "parameters": generation_plan(NOW).parameters,
                    "selected_at": NOW,
                }
            )
        )


@pytest.mark.parametrize("autobegin", [False, True])
def test_registration_requires_explicit_transaction_before_queries(autobegin):
    with Session() as session:
        if autobegin:
            session.add(DailySession())
        with pytest.raises(RuntimeError, match="explicit Session.begin"):
            register_today_generation(session, None)
