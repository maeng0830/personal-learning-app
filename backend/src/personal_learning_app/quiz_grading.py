"""저장된 답변으로 구성하는 불변 채점 입력입니다."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from personal_learning_app.learning import LearningModel
from personal_learning_app.learning_llm import MAX_LLM_INPUT_BYTES, SubjectiveGradingRequest


class GradingPlan(LearningModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    execution_backend: Literal["SCRIPTED"]
    request: SubjectiveGradingRequest

    @model_validator(mode="after")
    def bounded_plan(self) -> Self:
        if len(self.model_dump_json().encode("utf-8")) > MAX_LLM_INPUT_BYTES:
            raise ValueError("Grading plan too large")
        return self
