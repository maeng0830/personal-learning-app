"""퀴즈 생성 계획의 불변 입력과 서울 날짜 경계입니다. 출제 허가는 별도입니다."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, field_validator, model_validator

from personal_learning_app.knowledge import Identifier, JsonArray
from personal_learning_app.learning import LearningModel, LearningParameters
from personal_learning_app.learning_llm import MAX_LLM_INPUT_BYTES, GenerationSlot

SEOUL = ZoneInfo("Asia/Seoul")
MAX_GENERATION_PLAN_BYTES = MAX_LLM_INPUT_BYTES


def session_window(now: datetime) -> tuple[date, datetime]:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Aware timestamp required")
    day = now.astimezone(SEOUL).date()
    deadline = datetime.combine(day + timedelta(days=1), time.min, tzinfo=SEOUL)
    return day, deadline.astimezone(UTC)


class GenerationPlan(LearningModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    execution_backend: Literal["SCRIPTED"]
    selected_at: AwareDatetime
    prompt_version: Identifier
    parameters: LearningParameters
    slots: Annotated[JsonArray[GenerationSlot], Field(min_length=1)]

    @field_validator("selected_at")
    @classmethod
    def selected_utc(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError, ValueError:
            raise ValueError("Selection timestamp out of range") from None

    @model_validator(mode="after")
    def consistent_plan(self) -> Self:
        if (
            len({slot.slot_no for slot in self.slots}) != len(self.slots)
            or len({slot.unit for slot in self.slots}) != len(self.slots)
            or any(
                slot.recipe.prior_version != self.parameters.prior_version for slot in self.slots
            )
        ):
            raise ValueError("Duplicate slot/unit or mismatched prior version")
        if len(self.model_dump_json().encode("utf-8")) > MAX_GENERATION_PLAN_BYTES:
            raise ValueError("Generation plan too large")
        return self
