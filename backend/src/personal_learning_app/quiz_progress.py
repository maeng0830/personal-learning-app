"""공개된 세션의 자정 미제출 판정을 불변 시각으로 재구성합니다."""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import (
    DailySession,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz_storage import _require_flushed_quiz_state


def abandoned_at_deadline(session: Session, daily: DailySession, now: datetime) -> bool:
    """현재 유효 집합이 줄어도 자정 당시의 미제출을 완료로 바꾸지 않습니다."""
    if daily.status == "ABANDONED":
        return True
    if (
        now < daily.deadline_at
        or daily.published_at is None
        or daily.published_at >= daily.deadline_at
    ):
        return False
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return (
            session.scalar(
                select(QuizItem.id)
                .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
                .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
                .outerjoin(QuizResponse, QuizResponse.item_id == QuizItem.id)
                .where(
                    QuizGenerationJob.session_id == daily.id,
                    QuizSlot.status == "VALIDATED",
                    (QuizItem.invalidated_at.is_(None))
                    | (QuizItem.invalidated_at >= daily.deadline_at),
                    (QuizResponse.id.is_(None)) | (QuizResponse.accepted_at >= daily.deadline_at),
                )
                .limit(1)
            )
            is not None
        )


def close_abandoned_session(session: Session, daily: DailySession, now: datetime) -> None:
    """호출자가 control→daily 잠금을 보유한 효력 변경 트랜잭션에서 호출합니다."""
    require_transaction(session)
    if daily.status != "ABANDONED" and abandoned_at_deadline(session, daily, now):
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily.id)
            .values(status="ABANDONED", closed_at=daily.deadline_at, closed_reason="DATE_EXPIRED")
        )
