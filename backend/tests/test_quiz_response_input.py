from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from personal_learning_app.quiz_response import (
    AnswerSubmission,
    McqAnswer,
    SubjectiveAnswer,
    validate_submission,
)
from personal_learning_app.quiz_response_storage import store_response


def submission(**overrides):
    return (
        dict(
            submission_key=uuid4(),
            question_version=1,
            confidence=3,
            answer={"format": "MCQ", "choice_id": "A"},
        )
        | overrides
    )


@pytest.mark.parametrize(
    "change",
    [
        {"question_version": True},
        {"confidence": True},
        {"confidence": 0},
        {"confidence": 5},
        {"confidence": "3"},
        {"question_version": 2},
        {"answer": {"format": "MCQ", "choice_id": "A", "text": "answer"}},
        {"answer": {"format": "SUBJECTIVE", "text": "  "}},
        {"answer": {"format": "SUBJECTIVE", "text": "a" * 4001}},
        {"answer": {"format": "SUBJECTIVE", "text": "a\x00b"}},
        {"answer": {"format": "SUBJECTIVE", "text": "\ud800"}},
    ],
)
def test_rejects_invalid_submission(change):
    with pytest.raises(ValidationError):
        validate_submission(submission(**change))


def test_normalization_and_model_revalidation():
    value = validate_submission(submission(answer={"format": "SUBJECTIVE", "text": " \n답변\t "}))
    assert value.answer.text == "답변"
    assert validate_submission(value) == value
    forged = value.model_copy(update={"confidence": True})
    with pytest.raises(ValidationError):
        validate_submission(forged)
    assert AnswerSubmission.model_validate_json(value.model_dump_json()) == value


@pytest.mark.parametrize("outer_model", [False, True])
@pytest.mark.parametrize(
    "changes",
    [
        {"text": ""},
        {"text": "a" * 4001},
        {"text": "a\x00b"},
        {"choice_id": True},
    ],
)
def test_nested_answer_models_are_revalidated(outer_model, changes):
    answer = (
        McqAnswer(format="MCQ", choice_id="A")
        if "choice_id" in changes
        else SubjectiveAnswer(format="SUBJECTIVE", text="답변")
    )
    value = submission(answer=answer.model_copy(update=changes))
    original_answer = value["answer"]
    if outer_model:
        value = AnswerSubmission.model_construct(**value)
    with pytest.raises(ValidationError):
        validate_submission(value)
    assert dict(original_answer) == dict(answer) | changes


@pytest.mark.parametrize("outer_model", [False, True])
def test_nested_answer_models_are_normalized_without_mutating_input(outer_model):
    answer = SubjectiveAnswer(format="SUBJECTIVE", text="답변").model_copy(
        update={"text": " \n답변\t "}
    )
    value = submission(answer=answer)
    if outer_model:
        value = AnswerSubmission.model_construct(**value)
    assert validate_submission(value).answer.text == "답변"
    assert answer.text == " \n답변\t "


def test_requires_explicit_transaction_before_any_database_access():
    with Session(create_engine("sqlite://")) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            store_response(session, uuid4(), submission())
