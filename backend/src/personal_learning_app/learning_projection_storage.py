"""미게시 계산 결과를 저장합니다. 최신 확정·지식/lease 검사는 향후 게시 서비스 책임입니다."""

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning import LearningProjection, LearningUnitKey, RecipeKey
from personal_learning_app.learning_models import (
    GenerationRecipe,
    LearningUnit,
    LearningUnitState,
    RecipeState,
)
from personal_learning_app.learning_storage import get_generation_recipe, get_learning_unit
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _require_flushed_quiz_state,
)

_PROJECTION = TypeAdapter(LearningProjection)


def _json_value(value):
    if isinstance(value, (LearningUnitKey, RecipeKey)):
        return dict(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError


def _validated_projection(projection: LearningProjection) -> LearningProjection:
    try:
        if type(projection) is not LearningProjection:
            raise ValueError
        # dataclass와 model_construct/model_copy로 우회한 내부 입력도 다시 검사합니다.
        # 타입 기반 serializer의 수치 변환을 피하고 bool도 원래 타입으로 재검증합니다.
        result = _PROJECTION.validate_json(
            json.dumps(asdict(projection), default=_json_value, allow_nan=False), strict=True
        )
        if len({s.unit for s in result.units}) != len(result.units) or len(
            {s.recipe for s in result.recipes}
        ) != len(result.recipes):
            raise ValueError
        for state in result.units:
            counts = (
                state.effective_answer_count,
                state.correct_count,
                state.partial_count,
                state.incorrect_count,
            )
            if not (
                all(0 <= count <= 2**63 - 1 for count in counts)
                and state.effective_answer_count > 0
                and state.effective_answer_count == sum(counts[1:])
                and -3 <= state.theta <= 3
                and 0 <= state.uncertainty <= 1
                and 1 <= state.interval_days <= 30
                and 0 <= state.high_confidence_error_count <= min(5, state.incorrect_count)
                and state.last_answer_at.utcoffset() is not None
                and state.next_review_at.utcoffset() is not None
                and state.next_review_at.astimezone(UTC)
                == state.last_answer_at.astimezone(UTC) + timedelta(days=state.interval_days)
            ):
                raise ValueError
        for state in result.recipes:
            if not (
                -1 <= state.calibration_offset <= 1
                and 0 < state.effective_answer_count <= 2**63 - 1
            ):
                raise ValueError
        if sum(s.effective_answer_count for s in result.units) != sum(
            s.effective_answer_count for s in result.recipes
        ):
            raise ValueError
        return result
    except ValueError, TypeError, AttributeError, OverflowError:
        raise QuizStorageError("LEARNING_PROJECTION_INVALID") from None


def get_learning_unit_state(session: Session, unit_id: UUID) -> LearningUnitState | None:
    """저장 값만 조회합니다. 게시 여부·현재 출제 허가를 뜻하지 않습니다."""
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(LearningUnitState)
            .where(LearningUnitState.unit_id == unit_id)
            .execution_options(populate_existing=True)
        )


def get_recipe_state(session: Session, recipe_id: UUID) -> RecipeState | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(RecipeState)
            .where(RecipeState.recipe_id == recipe_id)
            .execution_options(populate_existing=True)
        )


def replace_learning_projection(
    session: Session, projection: LearningProjection, *, source_version: int
) -> None:
    """호출자 소유 루트 트랜잭션에서 전체 결과를 교체하고 미게시 상태를 유지합니다."""
    require_transaction(session)
    result = _validated_projection(projection)
    _replace_learning_projection(session, result, source_version=source_version)


def _replace_learning_projection(
    session: Session, result: LearningProjection, *, source_version: int
) -> None:
    """검증된 결과를 저장합니다. 호출자가 트랜잭션과 게시 조건을 관리합니다."""
    if type(source_version) is not int or not 0 <= source_version <= 2**63 - 1:
        raise QuizStorageError("LEARNING_PROJECTION_INVALID")
    if source_version == 0 and (result.units or result.recipes):
        raise QuizStorageError("LEARNING_PROJECTION_INVALID")
    with session.no_autoflush:
        if any(
            isinstance(row, (LearningUnitState, RecipeState, LearningUnit, GenerationRecipe))
            for row in session.new | session.deleted | session.dirty
        ):
            raise QuizStorageError("PENDING_QUIZ_CHANGES")
        control = _lock_control(session)
        if control.source_version != source_version or not control.projection_rebuild_required:
            raise QuizStorageError("LEARNING_STATE_CONFLICT")
        units, recipes = [], []
        for state in result.units:
            unit = get_learning_unit(session, state.unit)
            if unit is None:
                raise QuizStorageError("LEARNING_IDENTITY_MISSING")
            units.append(
                dict(
                    unit_id=unit.id,
                    source_version=source_version,
                    algorithm_version="simple-learning-v1",
                    **{
                        field: getattr(state, field)
                        for field in state.__dataclass_fields__
                        if field != "unit"
                    },
                )
            )
        for state in result.recipes:
            recipe = get_generation_recipe(session, state.recipe)
            if recipe is None:
                raise QuizStorageError("LEARNING_IDENTITY_MISSING")
            recipes.append(
                dict(
                    recipe_id=recipe.id,
                    source_version=source_version,
                    algorithm_version="simple-learning-v1",
                    calibration_offset=state.calibration_offset,
                    effective_answer_count=state.effective_answer_count,
                )
            )
        session.execute(delete(LearningUnitState))
        session.execute(delete(RecipeState))
        if units:
            session.execute(insert(LearningUnitState), units)
        if recipes:
            session.execute(insert(RecipeState), recipes)
