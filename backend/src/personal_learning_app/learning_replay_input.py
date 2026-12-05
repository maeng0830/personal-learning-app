"""확정 이벤트를 같은 읽기 snapshot에서 응답별 불변 계산 입력으로 결합합니다."""

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from personal_learning_app.learning import LearningObservation
from personal_learning_app.learning_event_storage import _event_values
from personal_learning_app.learning_models import (
    GradingOutcome,
    LearningControl,
    LearningEvent,
    LearningReplayJob,
    QuizItem,
    QuizResponse,
)
from personal_learning_app.learning_replay_storage import (
    LearningReplayClaim,
    _check_replay_execution,
    _knowledge_heads,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now


@dataclass(frozen=True)
class LearningReplayInput:
    claim: LearningReplayClaim
    read_at: datetime
    observations: tuple[LearningObservation, ...]


def load_learning_replay_input(engine: Engine, claim: LearningReplayClaim) -> LearningReplayInput:
    """연결·잠금·ORM 객체를 반환하지 않습니다. 현재 지식 효력과 최종 게시는 별도입니다."""
    if engine.dialect.name != "postgresql":
        raise QuizStorageError("REPLAY_DATABASE_REQUIRED")
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with Session(connection) as session, session.begin():
            session.execute(text("SET TRANSACTION READ ONLY"))
            control = session.get(LearningControl, 1)
            if control is None:
                raise QuizStorageError("CONTROL_NOT_INITIALIZED")
            job = session.get(LearningReplayJob, claim.job_id)
            _check_replay_execution(session, control, job, claim)
            if (
                control.source_version != claim.target_source_version
                or _knowledge_heads(session) != claim.knowledge_heads
            ):
                raise QuizStorageError("REPLAY_INPUT_CHANGED")
            read_at = _now(session)
            rows = session.execute(
                select(LearningEvent, QuizResponse, GradingOutcome, QuizItem)
                .join(QuizResponse, QuizResponse.id == LearningEvent.response_id)
                .join(GradingOutcome, GradingOutcome.id == LearningEvent.outcome_id)
                .join(QuizItem, QuizItem.id == QuizResponse.item_id)
                .order_by(LearningEvent.source_version)
            ).all()
            if len(rows) != claim.target_source_version:
                raise QuizStorageError("LEARNING_EVENT_MISSING")
            combined = {}
            excluded = set()
            invalidated = set()
            for version, (event, response, outcome, item) in enumerate(rows, 1):
                if event.source_version != version:
                    raise QuizStorageError("LEARNING_EVENT_MISSING")
                values = _event_values(session, response, outcome, event.event_type, item=item)
                if any(getattr(event, key) != value for key, value in values.items()):
                    raise QuizStorageError("LEARNING_INPUT_INVALID")
                if event.response_id in excluded:
                    raise QuizStorageError("LEARNING_INPUT_INVALID")
                try:
                    observation = LearningObservation.model_validate_json(
                        json.dumps(event.data["observation"])
                    )
                except ValueError, TypeError, KeyError:
                    raise QuizStorageError("LEARNING_INPUT_INVALID") from None
                combined[event.response_id] = observation
                if event.event_type == "EXCLUDED":
                    excluded.add(event.response_id)
                if item.invalidated_at is not None:
                    invalidated.add(event.response_id)
            if invalidated - excluded:
                raise QuizStorageError("LEARNING_EVENT_MISSING")
            observations = tuple(sorted(combined.values(), key=lambda value: value.receipt_seq))
            if len({value.receipt_seq for value in observations}) != len(observations):
                raise QuizStorageError("LEARNING_INPUT_INVALID")
            result = LearningReplayInput(claim, read_at, observations)
    return result
