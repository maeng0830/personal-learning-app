import json
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from personal_learning_app.learning import (
    V1_PARAMETERS,
    LearningCalculationError,
    LearningObservation,
    LearningParameters,
    LearningUnitKey,
    RecipeKey,
    estimate_item_difficulty,
    replay_learning,
    target_item_difficulty,
)

ACCEPTED = datetime(2026, 12, 1, 10, tzinfo=UTC)
UNIT = LearningUnitKey(vault_id="vault:demo", concept_id="concept:a", objective="COMPARE")
RECIPE = RecipeKey(
    prior_version="recipe-prior-v1",
    format="MCQ",
    objective="COMPARE",
    reasoning_depth=1,
    context_complexity=1,
)


def observation(seq=1, **changes):
    values = {
        "response_id": UUID(int=seq),
        "receipt_seq": seq,
        "unit": UNIT,
        "recipe": RECIPE,
        "item_estimated_b": 0.0,
        "score": 1,
        "max_score": 1,
        "confidence": 4,
        "contribution_weight": 1.0,
        "accepted_at": ACCEPTED + timedelta(days=seq - 1),
        "valid": True,
        "parameters": V1_PARAMETERS,
    }
    values.update(changes)
    return LearningObservation(**values)


def history():
    return [
        observation(1),
        observation(2, score=0, confidence=3),
        observation(
            3,
            unit=LearningUnitKey(
                vault_id="vault:demo", concept_id="concept:b", objective="COMPARE"
            ),
            score=0,
        ),
        observation(
            4,
            recipe=RecipeKey(**(RECIPE.model_dump() | {"format": "SUBJECTIVE"})),
            score=2,
            max_score=3,
            confidence=2,
            item_estimated_b=0.2,
        ),
        observation(5, confidence=1),
    ]


@pytest.mark.parametrize(
    "score,maximum,theta,offset,interval,counts",
    [
        (0, 1, -0.075, 0.025, 1, (0, 0, 1)),
        (1, 1, 0.075, -0.025, 2, (1, 0, 0)),
        (0, 3, -0.075, 0.025, 1, (0, 0, 1)),
        (1, 3, -0.025, 0.008333333333, 1, (0, 1, 0)),
        (2, 3, 0.025, -0.008333333333, 1, (0, 1, 0)),
        (3, 3, 0.075, -0.025, 2, (1, 0, 0)),
    ],
)
def test_initial_scores_use_full_integer_ratio(score, maximum, theta, offset, interval, counts):
    item = observation(
        score=score,
        max_score=maximum,
        recipe=RecipeKey(
            **(RECIPE.model_dump() | {"format": "MCQ" if maximum == 1 else "SUBJECTIVE"})
        ),
    )
    result = replay_learning([item])
    state = result.units[0]
    assert state.theta == pytest.approx(theta, abs=1e-10, rel=0)
    assert result.recipes[0].calibration_offset == pytest.approx(offset, abs=1e-10, rel=0)
    assert state.interval_days == interval
    assert state.next_review_at == ACCEPTED + timedelta(days=interval)
    assert (state.correct_count, state.partial_count, state.incorrect_count) == counts
    assert state.uncertainty == 0.5


def test_golden_history_and_completion_order_do_not_change_receipt_order():
    # 독립적인 Decimal 60자리 계산으로 고정한 값이며 구현의 출력에서 생성하지 않습니다.
    items = history()
    expected = replay_learning(items)
    assert expected.units[0].theta == pytest.approx(0.103652046789, abs=1e-10, rel=0)
    assert expected.units[1].theta == -0.075
    assert expected.recipes[0].calibration_offset == pytest.approx(0.001309136751, abs=1e-10, rel=0)
    assert expected.recipes[1].calibration_offset == pytest.approx(
        -0.010859819014, abs=1e-10, rel=0
    )
    assert expected.recipes[0].effective_answer_count == 4
    assert expected.units[0].effective_answer_count == 4
    assert expected.units[0].uncertainty == 0.2
    assert expected.units[0].interval_days == 2
    assert expected.units[0].high_confidence_error_count == 1
    assert expected.units[0].next_review_at == ACCEPTED + timedelta(days=6)
    for completion_order in permutations(items):
        assert replay_learning(completion_order) == expected


def test_invalidation_recalculates_later_errors_and_shared_recipe_from_original_inputs():
    items = history()
    original = [item.model_dump_json() for item in items]
    full = replay_learning(items)
    items[0] = LearningObservation(**(items[0].model_dump() | {"valid": False}))
    result = replay_learning(items)
    assert result.units[0].theta == pytest.approx(0.036738501343, abs=1e-10, rel=0)
    assert result.units[0].theta != pytest.approx(full.units[0].theta - 0.075, abs=1e-10)
    assert result.recipes[0].calibration_offset == pytest.approx(0.024503165393, abs=1e-10, rel=0)
    assert result.recipes[1].calibration_offset == pytest.approx(-0.011749332507, abs=1e-10, rel=0)
    assert items[0].score == 1
    assert [item.model_dump_json() for item in items[1:]] == original[1:]
    assert result == replay_learning(items[1:])


def test_late_grade_replaces_missing_contribution_without_turning_null_into_zero():
    items = history()
    pending = LearningObservation(**(items[0].model_dump() | {"score": None}))
    assert replay_learning([pending, *items[1:]]) == replay_learning(items[1:])
    assert replay_learning([*items[1:], items[0]]) == replay_learning(items)
    assert replay_learning([pending]).units == ()
    assert replay_learning([pending]).recipes == ()
    assert replay_learning([]).units == ()
    invalid = LearningObservation(**(items[0].model_dump() | {"valid": False}))
    assert replay_learning([invalid]).units == ()


def test_review_interval_growth_partial_halving_floor_and_failure_reset():
    successes = [observation(seq) for seq in range(1, 7)]
    assert [replay_learning(successes[:n]).units[0].interval_days for n in range(1, 7)] == [
        2,
        4,
        8,
        16,
        30,
        30,
    ]
    subjective = RecipeKey(**(RECIPE.model_dump() | {"format": "SUBJECTIVE"}))
    partials = [observation(seq, score=2, max_score=3, recipe=subjective) for seq in range(6, 12)]
    assert [
        replay_learning([*successes[:5], *partials[:n]]).units[0].interval_days for n in range(1, 7)
    ] == [15, 7, 3, 1, 1, 1]
    assert replay_learning([*successes, observation(7, score=0)]).units[0].interval_days == 1


@pytest.mark.parametrize("confidence,expected", [(1, 0), (2, 0), (3, 1), (4, 1)])
def test_confidence_only_changes_risk(confidence, expected):
    result = replay_learning([observation(score=0, confidence=confidence)])
    assert result.units[0].high_confidence_error_count == expected
    assert replace(result.units[0], high_confidence_error_count=0) == replace(
        replay_learning([observation(score=0, confidence=1)]).units[0],
        high_confidence_error_count=0,
    )
    assert result.recipes == replay_learning([observation(score=0, confidence=1)]).recipes


def test_risk_window_filters_ungraded_invalid_and_other_units_before_taking_last_five():
    items = [observation(1, score=0)]
    items.extend(observation(seq) for seq in range(2, 6))
    items.extend(observation(seq, score=None) for seq in range(6, 12))
    items.extend(observation(seq, score=0, valid=False) for seq in range(12, 18))
    other = LearningUnitKey(**(UNIT.model_dump() | {"concept_id": "concept:b"}))
    items.extend(observation(seq, unit=other) for seq in range(18, 24))
    assert replay_learning(items).units[0].high_confidence_error_count == 1
    assert replay_learning([*items, observation(24)]).units[0].high_confidence_error_count == 0
    excluded_latest = observation(24, valid=False)
    assert replay_learning([*items, excluded_latest]).units[0].high_confidence_error_count == 1
    subjective = RecipeKey(**(RECIPE.model_dump() | {"format": "SUBJECTIVE"}))
    partial = observation(score=1, max_score=3, recipe=subjective)
    assert replay_learning([partial]).units[0].high_confidence_error_count == 0


def test_same_concept_in_different_vaults_or_objectives_has_separate_state():
    items = [observation(1, score=0)]
    other_vault = LearningUnitKey(**(UNIT.model_dump() | {"vault_id": "vault:other"}))
    other_goal = LearningUnitKey(**(UNIT.model_dump() | {"objective": "APPLY"}))
    goal_recipe = RecipeKey(**(RECIPE.model_dump() | {"objective": "APPLY"}))
    items.extend(
        [observation(2, unit=other_vault), observation(3, unit=other_goal, recipe=goal_recipe)]
    )
    result = replay_learning(items)
    assert len(result.units) == 3
    assert all(state.effective_answer_count == 1 for state in result.units)


@pytest.mark.parametrize("score,b,theta,offset", [(1, 3.0, 3.0, -1.0), (0, -3.0, -3.0, 1.0)])
def test_long_history_clamps_mastery_and_recipe_offsets(score, b, theta, offset):
    result = replay_learning(
        observation(seq, score=score, item_estimated_b=b) for seq in range(1, 1001)
    )
    assert result.units[0].theta == theta
    assert result.recipes[0].calibration_offset == offset
    assert result.units[0].interval_days == (30 if score == 1 else 1)


def test_snapshot_is_complete_immutable_and_can_be_restored_without_current_defaults(monkeypatch):
    # v1의 과거 입력을 고정합니다. 현재 기본값에서 fixture를 재생성하지 않습니다.
    encoded = (Path(__file__).parent / "fixtures" / "learning-v1-observation.json").read_text()
    monkeypatch.setattr("personal_learning_app.learning.V1_PARAMETERS", None)
    restored = LearningObservation.model_validate_json(encoded)
    assert restored.model_dump(mode="json") == json.loads(encoded)
    result = replay_learning([restored])
    assert result.units[0].theta == pytest.approx(0.103496172169, abs=1e-10, rel=0)
    assert result.recipes[0].calibration_offset == pytest.approx(-0.034498724056, abs=1e-10, rel=0)
    assert result.units[0].next_review_at == ACCEPTED + timedelta(days=2)
    assert estimate_item_difficulty(restored.recipe, restored.parameters) == 0.8
    with pytest.raises(ValidationError):
        restored.parameters.mastery_rate = 0.5
    with pytest.raises(ValidationError):
        restored.confidence = 1
    with pytest.raises(FrozenInstanceError):
        replay_learning([restored]).units[0].theta = 1.0
    incomplete = json.loads(encoded)
    del incomplete["parameters"]["mastery_rate"]
    with pytest.raises(ValidationError):
        LearningObservation.model_validate_json(json.dumps(incomplete))


@pytest.mark.parametrize(
    "field,value",
    [
        ("algorithm_version", "future-v2"),
        ("prior_version", "future-prior-v2"),
        ("mastery_rate", 0.2),
        ("recipe_rate", float("nan")),
        ("theta_max", float("inf")),
        ("rounding_digits", True),
        ("risk_window", "5"),
        ("interval_max", 60),
        ("objective_offsets", (-0.7, -0.3, 0.0, 0.4, 0.8)),
    ],
)
def test_parameters_reject_unknown_version_altered_values_and_invalid_types(field, value):
    with pytest.raises(ValidationError):
        LearningParameters(**(V1_PARAMETERS.model_dump() | {field: value}))


@pytest.mark.parametrize(
    "changes",
    [
        {"score": True},
        {"score": "1"},
        {"score": 1.0},
        {"score": -1},
        {"score": 2},
        {"max_score": True},
        {"max_score": 3},
        {"confidence": True},
        {"confidence": 0},
        {"confidence": 5},
        {"confidence": "3"},
        {"receipt_seq": True},
        {"receipt_seq": 0},
        {"receipt_seq": 2**63},
        {"item_estimated_b": True},
        {"item_estimated_b": float("nan")},
        {"item_estimated_b": float("inf")},
        {"item_estimated_b": -3.1},
        {"valid": 1},
        {"contribution_weight": True},
        {"contribution_weight": 0.5},
        {"accepted_at": ACCEPTED.replace(tzinfo=None)},
        {"accepted_at": datetime.max.replace(tzinfo=UTC)},
        {"unsupported": "private-input"},
        {"unit": LearningUnitKey(**(UNIT.model_dump() | {"objective": "APPLY"}))},
    ],
)
def test_invalid_observations_are_rejected(changes):
    with pytest.raises(ValidationError):
        observation(**changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"reasoning_depth": True},
        {"reasoning_depth": 0},
        {"context_complexity": 5},
        {"format": "ESSAY"},
        {"objective": "UNKNOWN"},
        {"prior_version": "v2"},
    ],
)
def test_invalid_recipe_features_are_rejected(changes):
    with pytest.raises(ValidationError):
        RecipeKey(**(RECIPE.model_dump() | changes))


@pytest.mark.parametrize("changes", [{}, {"response_id": UUID(int=2)}, {"receipt_seq": 2}])
def test_duplicate_response_or_receipt_is_rejected_even_when_ungraded(changes):
    duplicate = LearningObservation(**(observation().model_dump() | changes | {"score": None}))
    with pytest.raises(LearningCalculationError, match="DUPLICATE_LEARNING_INPUT"):
        replay_learning([observation(), duplicate])


def test_receipt_order_and_original_accepted_time_override_wall_clock_order():
    older_clock = observation(2, accepted_at=ACCEPTED - timedelta(hours=1))
    assert replay_learning([older_clock, observation()]).units[0].next_review_at == (
        older_clock.accepted_at + timedelta(days=4)
    )
    local = observation(accepted_at=datetime(2026, 12, 1, 19, tzinfo=timezone(timedelta(hours=9))))
    assert local.accepted_at == ACCEPTED


@pytest.mark.parametrize(
    "objective,expected",
    [("RECALL", -0.8), ("UNDERSTAND", -0.3), ("COMPARE", 0.0), ("APPLY", 0.4), ("ANALYZE", 0.8)],
)
def test_initial_objective_priors(objective, expected):
    recipe = RecipeKey(**(RECIPE.model_dump() | {"objective": objective}))
    assert estimate_item_difficulty(recipe, V1_PARAMETERS) == expected


@pytest.mark.parametrize(
    "feature,value,expected",
    [
        ("reasoning_depth", 1, 0.0),
        ("reasoning_depth", 2, 0.2),
        ("reasoning_depth", 3, 0.5),
        ("reasoning_depth", 4, 0.8),
        ("context_complexity", 1, 0.0),
        ("context_complexity", 2, 0.15),
        ("context_complexity", 3, 0.3),
        ("context_complexity", 4, 0.45),
        ("format", "MCQ", 0.0),
        ("format", "SUBJECTIVE", 0.2),
    ],
)
def test_v1_feature_priors_are_fixed_independently(feature, value, expected):
    recipe = RecipeKey(**(RECIPE.model_dump() | {feature: value}))
    assert estimate_item_difficulty(recipe, V1_PARAMETERS) == expected


def test_feature_priors_and_calibration_are_added_then_clamped_without_rewriting_history():
    recipe = RecipeKey(
        prior_version="recipe-prior-v1",
        format="SUBJECTIVE",
        objective="APPLY",
        reasoning_depth=2,
        context_complexity=2,
    )
    assert estimate_item_difficulty(recipe, V1_PARAMETERS) == 0.95
    assert estimate_item_difficulty(recipe, V1_PARAMETERS, calibration_offset=0.1) == 1.05
    hardest = RecipeKey(
        **(
            recipe.model_dump()
            | {
                "objective": "ANALYZE",
                "reasoning_depth": 4,
                "context_complexity": 4,
            }
        )
    )
    assert estimate_item_difficulty(hardest, V1_PARAMETERS, calibration_offset=1.0) == 3.0
    item = observation(item_estimated_b=1.05)
    before = item.model_dump_json()
    result = replay_learning([item])
    assert result.units[0].theta == pytest.approx(0.111116234877, abs=1e-10, rel=0)
    assert result.units[0].theta > replay_learning([observation()]).units[0].theta
    assert item.model_dump_json() == before


@pytest.mark.parametrize(
    "role,gap", [("REVIEW", -0.4), ("STANDARD", 0.0), ("CHALLENGE", 0.3), ("SUBJECTIVE", 0.0)]
)
def test_role_targets_are_relative_to_current_mastery(role, gap):
    assert target_item_difficulty(0.0, role, V1_PARAMETERS) == gap
    assert target_item_difficulty(3.0, role, V1_PARAMETERS) == round(3.0 + gap, 12)


@pytest.mark.parametrize("invalid", [True, "0", float("nan"), float("inf"), -1.1, 1.1, 10**1000])
def test_invalid_calibration_is_rejected(invalid):
    with pytest.raises(LearningCalculationError, match="INVALID_LEARNING_INPUT"):
        estimate_item_difficulty(RECIPE, V1_PARAMETERS, calibration_offset=invalid)


@pytest.mark.parametrize(
    "theta,role",
    [(True, "STANDARD"), (float("nan"), "REVIEW"), (3.1, "CHALLENGE"), (0.0, "UNKNOWN")],
)
def test_invalid_target_is_rejected(theta, role):
    with pytest.raises(LearningCalculationError, match="INVALID_LEARNING_INPUT"):
        target_item_difficulty(theta, role, V1_PARAMETERS)
