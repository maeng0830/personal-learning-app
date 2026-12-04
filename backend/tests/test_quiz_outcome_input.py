from uuid import uuid4

import pytest
from learning_llm_helpers import grading_request, grading_response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from personal_learning_app.learning_llm import (
    LearningLlmError,
    TokenUsage,
    validate_grading_output,
    validate_grading_result,
)
from personal_learning_app.quiz_outcome_storage import (
    record_invalidated_outcome,
    store_mcq_response,
    store_subjective_outcome,
    store_ungraded_outcome,
)


def test_typed_grading_result_is_revalidated_and_preserved():
    request = grading_request()
    result = validate_grading_output(request, grading_response())
    assert validate_grading_result(request, result) == result
    assert validate_grading_result(request, dict(result)) == result


@pytest.mark.parametrize("target", ["score", "assessment", "usage", "rubric"])
def test_typed_grading_results_cannot_bypass_validation(target):
    request = grading_request()
    result = validate_grading_output(request, grading_response())
    if target == "score":
        result = result.model_copy(
            update={"output": result.output.model_copy(update={"score": True})}
        )
    elif target == "assessment":
        values = list(result.output.assessments)
        values[0] = values[0].model_copy(update={"awarded_points": True})
        result = result.model_copy(
            update={"output": result.output.model_copy(update={"assessments": tuple(values)})}
        )
    elif target == "usage":
        usage = TokenUsage(input_tokens=1, output_tokens=1).model_copy(
            update={"input_tokens": True}
        )
        result = result.model_copy(update={"usage": usage})
    else:
        result = result.model_copy(update={"output": result.output.model_copy(update={"score": 3})})
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        validate_grading_result(request, result)


@pytest.mark.parametrize("operation", ["mcq", "subjective", "ungraded", "invalidated"])
def test_explicit_root_transaction_required(operation):
    with Session(create_engine("sqlite://")) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            if operation == "mcq":
                store_mcq_response(session, uuid4(), {})
            elif operation == "subjective":
                store_subjective_outcome(
                    session, uuid4(), {}, execution_token=uuid4(), recovery_epoch=None
                )
            elif operation == "ungraded":
                store_ungraded_outcome(
                    session,
                    uuid4(),
                    "PERMANENT_ERROR",
                    execution_token=uuid4(),
                    recovery_epoch=None,
                )
            else:
                record_invalidated_outcome(session, uuid4())
