"""잠근 응답·결과로 불변 학습 이벤트를 저장합니다. 계산·게시는 후속 단계입니다."""

import json
from datetime import UTC
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning import LearningObservation
from personal_learning_app.learning_models import LearningControl, LearningEvent, QuizItem, QuizSlot
from personal_learning_app.learning_replay_storage import (
    _request_learning_replay,
    _require_learning_replay,
)
from personal_learning_app.learning_storage import get_generation_recipe, get_learning_unit
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _require_flushed_quiz_state,
)


def get_learning_events(session: Session, response_id: UUID) -> tuple[LearningEvent, ...]:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return tuple(
            session.scalars(
                select(LearningEvent)
                .where(LearningEvent.response_id == response_id)
                .order_by(LearningEvent.source_version)
                .execution_options(populate_existing=True)
            )
        )


def response_learning_input(session, response, *, score, max_score, valid):
    """같은 읽기 snapshot 또는 업무 잠금에서 계산 입력과 단위/Recipe 연결을 검증합니다."""
    try:
        snapshot = response.input_snapshot
        if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != 1:
            raise ValueError("Unsupported response snapshot")
        observation = LearningObservation.model_validate_json(
            json.dumps(
                dict(
                    response_id=str(response.id),
                    receipt_seq=response.receipt_seq,
                    accepted_at=response.accepted_at.isoformat(),
                    confidence=response.confidence,
                    unit=snapshot["slot"]["unit"],
                    recipe=snapshot["slot"]["recipe"],
                    item_estimated_b=snapshot["item_estimated_b"],
                    score=score,
                    max_score=max_score,
                    contribution_weight=snapshot["contribution_weight"],
                    parameters=snapshot["parameters"],
                    valid=valid,
                )
            )
        )
    except ValidationError, ValueError, TypeError, KeyError:
        raise QuizStorageError("LEARNING_INPUT_INVALID") from None
    unit = get_learning_unit(session, observation.unit)
    recipe = get_generation_recipe(session, observation.recipe)
    slot = session.execute(
        select(QuizSlot.unit_id, QuizSlot.recipe_id)
        .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
        .where(QuizItem.id == response.item_id)
    ).one_or_none()
    if unit is None or recipe is None or slot is None or tuple(slot) != (unit.id, recipe.id):
        raise QuizStorageError("LEARNING_INPUT_INVALID")
    return observation, unit.id, recipe.id


def _event_values(session, response, outcome, event_type, item):
    try:
        if outcome.response_id != response.id:
            raise ValueError("Outcome does not match response")
        if event_type == "GRADED" and outcome.status != "GRADED":
            raise ValueError("A graded event requires a score")
        invalidation = None
        if event_type == "EXCLUDED":
            if (
                item is None
                or item.id != response.item_id
                or item.invalidated_at is None
                or not item.invalidation_reason
            ):
                raise ValueError("A permanent invalidation is required")
            invalidation = dict(
                at=item.invalidated_at.astimezone(UTC).isoformat(), reason=item.invalidation_reason
            )
    except ValidationError, ValueError, TypeError, KeyError:
        raise QuizStorageError("LEARNING_INPUT_INVALID") from None
    observation, unit_id, recipe_id = response_learning_input(
        session,
        response,
        score=outcome.score,
        max_score=outcome.max_score,
        valid=event_type == "GRADED",
    )
    return dict(
        response_id=response.id,
        outcome_id=outcome.id,
        event_type=event_type,
        receipt_seq=response.receipt_seq,
        unit_id=unit_id,
        recipe_id=recipe_id,
        data=dict(
            schema_version=1,
            event_type=event_type,
            observation=observation.model_dump(mode="json"),
            invalidation=invalidation,
        ),
    )


def _record_learning_event(session, response, outcome, event_type, *, create=True, item=None):
    """호출자가 같은 루트 트랜잭션에서 응답·문항을 먼저 잠가야 합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control = _lock_control(session)
        values = _event_values(session, response, outcome, event_type, item)
        existing = next(
            (
                event
                for event in get_learning_events(session, response.id)
                if event.event_type == event_type
            ),
            None,
        )
        if existing is not None:
            if any(getattr(existing, key) != value for key, value in values.items()):
                raise QuizStorageError("LEARNING_EVENT_CONFLICT")
            _require_learning_replay(session, existing.source_version)
            return existing
        if not create:
            raise QuizStorageError("LEARNING_EVENT_MISSING")
        if control.source_version == 2**63 - 1:
            raise QuizStorageError("SOURCE_VERSION_EXHAUSTED")
        version = control.source_version + 1
        event = session.scalar(
            insert(LearningEvent)
            .values(id=uuid4(), source_version=version, **values)
            .returning(LearningEvent)
        )
        session.execute(
            update(LearningControl)
            .where(LearningControl.id == 1)
            .values(source_version=version, projection_rebuild_required=True)
        )
        _request_learning_replay(session)
        return event
