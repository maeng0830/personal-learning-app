import json
from uuid import uuid4

import pytest
from learning_llm_helpers import grading_request
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_grading_storage import (
    prepare_grading_restore,
    store_subjective_response,
)


def plan_data():
    return {
        "schema_version": 1,
        "execution_backend": "SCRIPTED",
        "request": grading_request().model_dump(mode="json"),
    }


def test_grading_plan_roundtrip_preserves_all_inputs():
    value = plan_data()
    plan = GradingPlan.model_validate_json(json.dumps(value))
    assert plan.model_dump(mode="json") == value
    assert GradingPlan.model_validate_json(plan.model_dump_json()) == plan


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"execution_backend": "OPENAI"},
        {"execution_backend": None},
        {"model": "unconfigured"},
    ],
)
def test_grading_plan_rejects_unsupported_contract(change):
    with pytest.raises(ValidationError):
        GradingPlan.model_validate_json(json.dumps(plan_data() | change))


@pytest.mark.parametrize("operation", ["store", "restore"])
def test_explicit_root_transaction_required_before_database_access(operation):
    with Session(create_engine("sqlite://")) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            if operation == "store":
                store_subjective_response(
                    session, uuid4(), {}, execution_backend="SCRIPTED", prompt_version="grading-v1"
                )
            else:
                prepare_grading_restore(session)
