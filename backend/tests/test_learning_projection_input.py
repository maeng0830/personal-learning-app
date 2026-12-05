from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_learning import observation

from personal_learning_app.learning import LearningProjection, replay_learning
from personal_learning_app.learning_projection_storage import (
    _validated_projection,
    replace_learning_projection,
)
from personal_learning_app.quiz_storage import QuizStorageError


def test_revalidates_calculated_and_empty_projection_without_changing_values():
    value = replay_learning([observation(), observation(2, score=0)])
    assert _validated_projection(value) == value
    assert _validated_projection(LearningProjection((), ())) == LearningProjection((), ())


@pytest.mark.parametrize(
    "change",
    [
        {"theta": True},
        {"theta": "0"},
        {"theta": float("nan")},
        {"theta": float("inf")},
        {"theta": 3.01},
        {"uncertainty": -0.01},
        {"uncertainty": 1.01},
        {"effective_answer_count": True},
        {"effective_answer_count": 0},
        {"effective_answer_count": 2**63},
        {"correct_count": -1},
        {"correct_count": 2},
        {"partial_count": 1},
        {"incorrect_count": 1},
        {"interval_days": True},
        {"interval_days": 0},
        {"interval_days": 31},
        {"high_confidence_error_count": True},
        {"high_confidence_error_count": -1},
        {"high_confidence_error_count": 1},
    ],
)
def test_rejects_forged_unit_results(change):
    value = replay_learning([observation()])
    forged = replace(value, units=(replace(value.units[0], **change),))
    with pytest.raises(QuizStorageError, match="LEARNING_PROJECTION_INVALID"):
        _validated_projection(forged)


@pytest.mark.parametrize("field", ["last_answer_at", "next_review_at"])
@pytest.mark.parametrize("naive", [False, True])
def test_rejects_inconsistent_or_naive_review_timestamps(field, naive):
    value = replay_learning([observation()])
    stamp = getattr(value.units[0], field)
    stamp = stamp.replace(tzinfo=None) if naive else stamp + timedelta(seconds=1)
    forged = replace(value, units=(replace(value.units[0], **{field: stamp}),))
    with pytest.raises(QuizStorageError, match="LEARNING_PROJECTION_INVALID"):
        _validated_projection(forged)


@pytest.mark.parametrize(
    "change",
    [
        {"calibration_offset": True},
        {"calibration_offset": "0"},
        {"calibration_offset": float("nan")},
        {"calibration_offset": -1.01},
        {"calibration_offset": 1.01},
        {"effective_answer_count": True},
        {"effective_answer_count": 0},
        {"effective_answer_count": 2**63},
        {"effective_answer_count": 2},
    ],
)
def test_rejects_forged_recipe_results(change):
    value = replay_learning([observation()])
    forged = replace(value, recipes=(replace(value.recipes[0], **change),))
    with pytest.raises(QuizStorageError, match="LEARNING_PROJECTION_INVALID"):
        _validated_projection(forged)


@pytest.mark.parametrize("kind", ["unit", "recipe", "unit_key", "recipe_key", "missing"])
def test_rejects_duplicate_missing_or_forged_identities(kind):
    value = replay_learning([observation()])
    if kind == "unit":
        value = replace(value, units=value.units * 2)
    elif kind == "recipe":
        value = replace(value, recipes=value.recipes * 2)
    elif kind == "unit_key":
        key = value.units[0].unit.model_copy(update={"objective": "secret-invalid"})
        value = replace(value, units=(replace(value.units[0], unit=key),))
    elif kind == "recipe_key":
        key = value.recipes[0].recipe.model_copy(update={"reasoning_depth": True})
        value = replace(value, recipes=(replace(value.recipes[0], recipe=key),))
    else:
        value = replace(value, recipes=())
    with pytest.raises(QuizStorageError, match="LEARNING_PROJECTION_INVALID") as error:
        _validated_projection(value)
    assert "secret-invalid" not in str(error.value)


def test_storage_requires_explicit_transaction_before_database_access():
    with Session(create_engine("sqlite://")) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            replace_learning_projection(session, LearningProjection((), ()), source_version=0)


@pytest.mark.parametrize("version", [True, "1", -1, 2**63])
def test_rejects_invalid_source_version_before_database_access(version):
    with Session(create_engine("sqlite://")) as session, session.begin():
        with pytest.raises(QuizStorageError, match="LEARNING_PROJECTION_INVALID"):
            replace_learning_projection(session, LearningProjection((), ()), source_version=version)
