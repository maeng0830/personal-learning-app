"""답변 정규화 계약입니다. 인증·현재 지식 게이트는 제출 서비스의 책임입니다."""

from collections.abc import Mapping
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, TypeAdapter, field_validator

from personal_learning_app.knowledge import Identifier
from personal_learning_app.learning import LearningModel
from personal_learning_app.learning_llm import QuestionText


class McqAnswer(LearningModel):
    format: Literal["MCQ"]
    choice_id: Identifier


class SubjectiveAnswer(LearningModel):
    format: Literal["SUBJECTIVE"]
    text: QuestionText

    @field_validator("text", mode="before")
    @classmethod
    def normalized_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("text")
    @classmethod
    def bounded_text(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 16 * 1024:
            raise ValueError("Answer too large")
        return value


class AnswerSubmission(LearningModel):
    submission_key: UUID
    question_version: Annotated[int, Field(ge=1, le=1)]
    confidence: Annotated[int, Field(ge=1, le=4)]
    answer: Annotated[McqAnswer | SubjectiveAnswer, Field(discriminator="format")]


_SUBMISSION_ADAPTER = TypeAdapter(AnswerSubmission)


def validate_submission(value: object) -> AnswerSubmission:
    if isinstance(value, AnswerSubmission):
        value = dict(value)
    if isinstance(value, Mapping) and isinstance(
        value.get("answer"), (McqAnswer, SubjectiveAnswer)
    ):
        value = dict(value) | {"answer": dict(value["answer"])}
    return _SUBMISSION_ADAPTER.validate_python(value)
