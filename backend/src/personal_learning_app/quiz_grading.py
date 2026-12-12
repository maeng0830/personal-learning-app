"""저장된 답변으로 구성하는 불변 채점 입력입니다."""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from personal_learning_app.learning import LearningModel
from personal_learning_app.learning_llm import MAX_LLM_INPUT_BYTES, SubjectiveGradingRequest
from personal_learning_app.openai_request import OpenAIExecution


class GradingPlan(LearningModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    execution_backend: Literal["SCRIPTED", "OPENAI", "UNCONFIGURED"]
    execution: OpenAIExecution | None = Field(default=None, exclude_if=lambda value: value is None)
    request: SubjectiveGradingRequest

    @model_validator(mode="after")
    def bounded_plan(self) -> Self:
        if (self.execution_backend == "OPENAI") != (self.execution is not None) or (
            self.execution and self.execution.policy.purpose != "SUBJECTIVE_GRADING"
        ):
            raise ValueError("Mismatched execution policy")
        if len(self.model_dump_json().encode("utf-8")) > MAX_LLM_INPUT_BYTES:
            raise ValueError("Grading plan too large")
        return self
