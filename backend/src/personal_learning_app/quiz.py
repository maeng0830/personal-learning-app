"""퀴즈 생성 계획의 불변 입력과 서울 날짜 경계입니다. 출제 허가는 별도입니다."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, field_validator, model_validator

from personal_learning_app.knowledge import Identifier, JsonArray
from personal_learning_app.learning import (
    LearningModel,
    LearningParameters,
    LearningUnitKey,
    RecipeKey,
)
from personal_learning_app.learning_llm import MAX_LLM_INPUT_BYTES, GenerationSlot
from personal_learning_app.openai_request import OpenAIExecution

SEOUL = ZoneInfo("Asia/Seoul")
MAX_GENERATION_PLAN_BYTES = MAX_LLM_INPUT_BYTES


def session_window(now: datetime) -> tuple[date, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Aware timestamp required")
    day = now.astimezone(SEOUL).date()
    deadline = datetime.combine(day + timedelta(days=1), time.min, tzinfo=SEOUL)
    return day, deadline.astimezone(UTC)


class SelectionCandidate(LearningModel):
    unit: LearningUnitKey
    scope_key: str
    import_id: UUID
    domain: str
    importance: int
    theta: float
    high_confidence_error_count: int
    effective_answer_count: int
    next_review_at: AwareDatetime | None
    last_exposed_at: AwareDatetime | None
    bucket: Literal["DUE", "NEW", "SUPPLEMENT"] | None
    reasons: tuple[str, ...]


class SelectionChoice(LearningModel):
    slot_no: int
    role: Literal["REVIEW", "STANDARD", "CHALLENGE", "SUBJECTIVE"]
    unit: LearningUnitKey
    recipe: RecipeKey
    target_b: float
    calibration_offset: float


class SelectionRecipeOffset(LearningModel):
    recipe: RecipeKey
    calibration_offset: float


class SelectionAudit(LearningModel):
    policy_version: Literal["daily-selection-v1"]
    source_version: Annotated[int, Field(ge=0)]
    candidates: tuple[SelectionCandidate, ...]
    choices: tuple[SelectionChoice, ...]
    recipe_offsets: tuple[SelectionRecipeOffset, ...] = ()


class GenerationPlan(LearningModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    execution_backend: Literal["SCRIPTED", "OPENAI"]
    execution: OpenAIExecution | None = Field(default=None, exclude_if=lambda value: value is None)
    selected_at: AwareDatetime
    prompt_version: Identifier
    parameters: LearningParameters
    slots: Annotated[JsonArray[GenerationSlot], Field(min_length=1)]
    selection: SelectionAudit | None = None

    @field_validator("selected_at")
    @classmethod
    def selected_utc(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError, ValueError:
            raise ValueError("Selection timestamp out of range") from None

    @model_validator(mode="after")
    def consistent_plan(self) -> Self:
        if (self.execution_backend == "OPENAI") != (self.execution is not None) or (
            self.execution and self.execution.policy.purpose != "QUIZ_GENERATION"
        ):
            raise ValueError("Mismatched execution policy")
        if (
            len({slot.slot_no for slot in self.slots}) != len(self.slots)
            or len({slot.unit for slot in self.slots}) != len(self.slots)
            or any(
                slot.recipe.prior_version != self.parameters.prior_version for slot in self.slots
            )
        ):
            raise ValueError("Duplicate slot/unit or mismatched prior version")
        if self.selection is not None:
            candidates = {candidate.unit: candidate for candidate in self.selection.candidates}
            if (
                len(candidates) != len(self.selection.candidates)
                or len(self.selection.choices) != len(self.slots)
                or any(
                    choice.slot_no != slot.slot_no
                    or choice.unit != slot.unit
                    or choice.recipe != slot.recipe
                    or slot.unit not in candidates
                    or candidates[slot.unit].reasons
                    for choice, slot in zip(self.selection.choices, self.slots, strict=True)
                )
            ):
                raise ValueError("Selection audit does not match plan")
        if len(self.model_dump_json().encode("utf-8")) > MAX_GENERATION_PLAN_BYTES:
            raise ValueError("Generation plan too large")
        return self
