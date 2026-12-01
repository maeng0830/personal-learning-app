"""학습 입력 snapshot을 검증하고 순수 계산을 수행합니다. DB·출제 허가는 별도입니다."""

import math
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from personal_learning_app.knowledge import Identifier, Objective

_V1_VALUES = MappingProxyType(
    {
        "algorithm_version": "simple-learning-v1",
        "prior_version": "recipe-prior-v1",
        "theta_initial": 0.0,
        "theta_min": -3.0,
        "theta_max": 3.0,
        "mastery_rate": 0.15,
        "offset_initial": 0.0,
        "offset_min": -1.0,
        "offset_max": 1.0,
        "recipe_rate": 0.05,
        "interval_initial": 1,
        "interval_min": 1,
        "interval_max": 30,
        "success_min": 2,
        "success_multiplier": 2,
        "partial_divisor": 2,
        "failure_interval": 1,
        "risk_window": 5,
        "high_confidence_min": 3,
        "rounding_digits": 12,
        "objective_offsets": (-0.8, -0.3, 0.0, 0.4, 0.8),
        "depth_offsets": (0.0, 0.2, 0.5, 0.8),
        "context_offsets": (0.0, 0.15, 0.3, 0.45),
        "format_offsets": (0.0, 0.2),
        "role_gaps": (-0.4, 0.0, 0.3, 0.0),
    }
)
_OBJECTIVES = ("RECALL", "UNDERSTAND", "COMPARE", "APPLY", "ANALYZE")
_FORMATS = ("MCQ", "SUBJECTIVE")
_ROLES = ("REVIEW", "STANDARD", "CHALLENGE", "SUBJECTIVE")


class LearningCalculationError(ValueError):
    """사용자 입력·답변을 포함하지 않는 계산 오류입니다."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class LearningModel(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False
    )


class LearningParameters(LearningModel):
    """v1 전체 snapshot입니다. 누락 필드를 현재 기본값으로 보충하지 않습니다."""

    algorithm_version: Literal["simple-learning-v1"]
    prior_version: Literal["recipe-prior-v1"]
    theta_initial: float
    theta_min: float
    theta_max: float
    mastery_rate: float
    offset_initial: float
    offset_min: float
    offset_max: float
    recipe_rate: float
    interval_initial: int
    interval_min: int
    interval_max: int
    success_min: int
    success_multiplier: int
    partial_divisor: int
    failure_interval: int
    risk_window: int
    high_confidence_min: int
    rounding_digits: int
    objective_offsets: tuple[float, float, float, float, float]
    depth_offsets: tuple[float, float, float, float]
    context_offsets: tuple[float, float, float, float]
    format_offsets: tuple[float, float]
    role_gaps: tuple[float, float, float, float]

    @model_validator(mode="after")
    def matches_version(self) -> Self:
        if self.model_dump() != _V1_VALUES:
            raise ValueError("Parameters do not match algorithm version")
        return self


V1_PARAMETERS = LearningParameters(**_V1_VALUES)


class LearningUnitKey(LearningModel):
    vault_id: Identifier
    concept_id: Identifier
    objective: Objective


class RecipeKey(LearningModel):
    prior_version: Literal["recipe-prior-v1"]
    format: Literal["MCQ", "SUBJECTIVE"]
    objective: Objective
    reasoning_depth: Annotated[int, Field(ge=1, le=4)]
    context_complexity: Annotated[int, Field(ge=1, le=4)]


class LearningObservation(LearningModel):
    response_id: UUID
    receipt_seq: Annotated[int, Field(ge=1, le=2**63 - 1)]
    unit: LearningUnitKey
    recipe: RecipeKey
    item_estimated_b: Annotated[float, Field(ge=-3, le=3)]
    score: Annotated[int, Field(ge=0, le=3)] | None
    max_score: Annotated[int, Field(ge=1, le=3)]
    confidence: Annotated[int, Field(ge=1, le=4)]
    contribution_weight: Annotated[float, Field(ge=1, le=1)]
    accepted_at: AwareDatetime
    valid: bool
    parameters: LearningParameters

    @field_validator("accepted_at")
    @classmethod
    def accepted_utc(cls, value: datetime) -> datetime:
        try:
            value = value.astimezone(UTC)
        except OverflowError, ValueError:
            raise ValueError("Accepted timestamp out of range") from None
        if value > datetime.max.replace(tzinfo=UTC) - timedelta(days=30):
            raise ValueError("Accepted timestamp out of range")
        return value

    @model_validator(mode="after")
    def consistent_input(self) -> Self:
        expected_max = 1 if self.recipe.format == "MCQ" else 3
        if self.max_score != expected_max or (
            self.score is not None and self.score > self.max_score
        ):
            raise ValueError("Score does not match question format")
        if self.unit.objective != self.recipe.objective:
            raise ValueError("Recipe objective does not match learning unit")
        return self


@dataclass(frozen=True)
class LearningUnitState:
    unit: LearningUnitKey
    theta: float
    uncertainty: float
    effective_answer_count: int
    correct_count: int
    partial_count: int
    incorrect_count: int
    interval_days: int
    next_review_at: datetime
    last_answer_at: datetime
    high_confidence_error_count: int


@dataclass(frozen=True)
class RecipeState:
    recipe: RecipeKey
    calibration_offset: float
    effective_answer_count: int


@dataclass(frozen=True)
class LearningProjection:
    units: tuple[LearningUnitState, ...]
    recipes: tuple[RecipeState, ...]


def _bounded_float(value: float, minimum: float, maximum: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not minimum <= value <= maximum
        or not math.isfinite(value)
    ):
        raise LearningCalculationError("INVALID_LEARNING_INPUT")
    return float(value)


def estimate_item_difficulty(
    recipe: RecipeKey, parameters: LearningParameters, *, calibration_offset: float = 0.0
) -> float:
    offset = _bounded_float(calibration_offset, parameters.offset_min, parameters.offset_max)
    prior = (
        parameters.objective_offsets[_OBJECTIVES.index(recipe.objective)]
        + parameters.depth_offsets[recipe.reasoning_depth - 1]
        + parameters.context_offsets[recipe.context_complexity - 1]
        + parameters.format_offsets[_FORMATS.index(recipe.format)]
    )
    return round(
        min(parameters.theta_max, max(parameters.theta_min, prior + offset)),
        parameters.rounding_digits,
    )


def target_item_difficulty(
    theta: float,
    role: Literal["REVIEW", "STANDARD", "CHALLENGE", "SUBJECTIVE"],
    parameters: LearningParameters,
) -> float:
    theta = _bounded_float(theta, parameters.theta_min, parameters.theta_max)
    if role not in _ROLES:
        raise LearningCalculationError("INVALID_LEARNING_INPUT")
    return round(theta + parameters.role_gaps[_ROLES.index(role)], parameters.rounding_digits)


def replay_learning(observations: Iterable[LearningObservation]) -> LearningProjection:
    """DB에서 확정한 유효성과 입력만 사용해 접수 순서로 전체를 재계산합니다."""
    ordered = sorted(observations, key=lambda observation: observation.receipt_seq)
    response_ids: set[UUID] = set()
    receipt_seqs: set[int] = set()
    for observation in ordered:
        if observation.response_id in response_ids or observation.receipt_seq in receipt_seqs:
            raise LearningCalculationError("DUPLICATE_LEARNING_INPUT")
        response_ids.add(observation.response_id)
        receipt_seqs.add(observation.receipt_seq)

    units: dict[LearningUnitKey, LearningUnitState] = {}
    recipes: dict[RecipeKey, RecipeState] = {}
    recent_errors: dict[LearningUnitKey, deque[bool]] = {}
    for observation in ordered:
        if not observation.valid or observation.score is None:
            continue
        params = observation.parameters
        previous = units.get(observation.unit)
        theta_before = previous.theta if previous else params.theta_initial
        interval_before = previous.interval_days if previous else params.interval_initial
        count = previous.effective_answer_count if previous else 0
        correct, partial, incorrect = (
            (previous.correct_count, previous.partial_count, previous.incorrect_count)
            if previous
            else (0, 0, 0)
        )

        # b와 정수 분자/분모는 당시 입력을 사용하고 확률·오차는 중간에 반올림하지 않습니다.
        expected = 1 / (1 + math.exp(-(theta_before - observation.item_estimated_b)))
        error = observation.score / observation.max_score - expected
        theta_after = theta_before + params.mastery_rate * observation.contribution_weight * error
        if observation.score == 0:
            incorrect += 1
            interval = params.failure_interval
        elif observation.score == observation.max_score:
            correct += 1
            interval = min(
                params.interval_max,
                max(params.success_min, params.success_multiplier * interval_before),
            )
        else:
            partial += 1
            interval = max(params.interval_min, interval_before // params.partial_divisor)

        window = recent_errors.setdefault(observation.unit, deque(maxlen=params.risk_window))
        window.append(
            observation.score == 0 and observation.confidence >= params.high_confidence_min
        )
        units[observation.unit] = LearningUnitState(
            unit=observation.unit,
            theta=round(
                min(params.theta_max, max(params.theta_min, theta_after)), params.rounding_digits
            ),
            uncertainty=round(1 / (1 + count + 1), params.rounding_digits),
            effective_answer_count=count + 1,
            correct_count=correct,
            partial_count=partial,
            incorrect_count=incorrect,
            interval_days=interval,
            next_review_at=observation.accepted_at + timedelta(days=interval),
            last_answer_at=observation.accepted_at,
            high_confidence_error_count=sum(window),
        )

        previous_recipe = recipes.get(observation.recipe)
        offset_before = (
            previous_recipe.calibration_offset if previous_recipe else params.offset_initial
        )
        offset = offset_before - params.recipe_rate * observation.contribution_weight * error
        recipes[observation.recipe] = RecipeState(
            recipe=observation.recipe,
            calibration_offset=round(
                min(params.offset_max, max(params.offset_min, offset)), params.rounding_digits
            ),
            effective_answer_count=(
                previous_recipe.effective_answer_count + 1 if previous_recipe else 1
            ),
        )

    return LearningProjection(
        units=tuple(
            units[key]
            for key in sorted(units, key=lambda key: (key.vault_id, key.concept_id, key.objective))
        ),
        recipes=tuple(
            recipes[key]
            for key in sorted(
                recipes,
                key=lambda key: (
                    key.prior_version,
                    key.format,
                    key.objective,
                    key.reasoning_depth,
                    key.context_complexity,
                ),
            )
        ),
    )
