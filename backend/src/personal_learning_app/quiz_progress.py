"""공개 세션의 진행 상태와 자정 미제출을 답변·결과·불변 시각으로 판정합니다."""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import (
    DailySession,
    GradingOutcome,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz_storage import _require_flushed_quiz_state


def public_session_rows(session: Session, daily: DailySession):
    if daily.published_at is None:
        return []
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.execute(
            select(QuizItem, QuizSlot.slot_no, QuizResponse.id, GradingOutcome.status)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .outerjoin(QuizResponse, QuizResponse.item_id == QuizItem.id)
            .outerjoin(GradingOutcome, GradingOutcome.response_id == QuizResponse.id)
            .where(QuizGenerationJob.session_id == daily.id, QuizSlot.status == "VALIDATED")
            .order_by(QuizSlot.slot_no)
        ).all()


def progress_summary(session, daily, now, rows):
    valid = [row for row in rows if row[0].invalidated_at is None]
    answered = sum(row[2] is not None for row in valid)
    pending = sum(row[2] is not None and row[3] is None for row in valid)
    ungraded = sum(row[3] is not None and row[3] != "GRADED" for row in valid)
    progress = daily.status
    if abandoned_at_deadline(session, daily, now):
        progress = "ABANDONED"
    elif daily.published_at is not None:
        if not valid:
            progress = "NO_VALID_ITEMS"
        elif answered < len(valid):
            progress = "IN_PROGRESS" if answered else "READY"
        elif pending:
            progress = "WAITING_FOR_GRADING"
        else:
            progress = "COMPLETED_WITH_UNGRADED" if ungraded else "COMPLETED"
    elif now >= daily.deadline_at and daily.status == "PLANNED":
        progress = "ABANDONED"
    return dict(
        progress=progress,
        published_count=len(rows),
        valid_count=len(valid),
        answered_count=answered,
        pending_grading_count=pending,
        ungraded_count=ungraded,
    )


def refresh_response_progress(session: Session, response_id, now: datetime) -> None:
    """호출자는 같은 세션의 control→daily 잠금을 보유합니다. 원래 자정 종료를 보존합니다."""
    require_transaction(session)
    daily = session.scalar(
        select(DailySession)
        .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
        .join(QuizSlot, QuizSlot.generation_job_id == QuizGenerationJob.id)
        .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
        .join(QuizResponse, QuizResponse.item_id == QuizItem.id)
        .where(QuizResponse.id == response_id)
        .execution_options(populate_existing=True)
    )
    state = progress_summary(session, daily, now, public_session_rows(session, daily))["progress"]
    terminal = state in {
        "ABANDONED",
        "COMPLETED",
        "COMPLETED_WITH_UNGRADED",
        "NO_VALID_ITEMS",
        "FAILED",
    }
    if state == daily.status:
        return
    session.execute(
        update(DailySession)
        .where(DailySession.id == daily.id)
        .values(
            status=state,
            closed_at=(daily.deadline_at if state == "ABANDONED" else now) if terminal else None,
            closed_reason=("DATE_EXPIRED" if state == "ABANDONED" else state) if terminal else None,
        )
    )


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
