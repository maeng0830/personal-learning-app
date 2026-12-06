"""새 지식 head와 의존 문항·응답의 효력 변경을 같은 import에 반영합니다."""

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import (
    DailySession,
    GradingJob,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz_knowledge import item_knowledge_use
from personal_learning_app.quiz_outcome_storage import record_invalidated_outcome
from personal_learning_app.quiz_progress import close_abandoned_session
from personal_learning_app.quiz_storage import _lock_control, _now


def invalidate_import_items(session: Session, *, vault_id: str, claim_ids: tuple[str, ...]) -> None:
    """지식 Vault→scope 잠금과 새 head flush 후에 호출합니다. commit/재계산은 하지 않습니다."""
    require_transaction(session)
    if not claim_ids:
        return
    with session.no_autoflush:
        _lock_control(session)
        item_ids = select(QuizItemClaim.item_id).where(
            QuizItemClaim.vault_id == vault_id, QuizItemClaim.claim_id.in_(claim_ids)
        )
        rows = session.execute(
            select(QuizItem.id, QuizGenerationJob.id, DailySession.id)
            .select_from(QuizItem)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .join(DailySession, DailySession.id == QuizGenerationJob.session_id)
            .where(QuizItem.id.in_(item_ids), QuizItem.invalidated_at.is_(None))
            .order_by(QuizItem.id)
        ).all()
        if not rows:
            return
        daily_ids = {row[2] for row in rows}
        dailies = session.scalars(
            select(DailySession)
            .where(DailySession.id.in_(daily_ids))
            .order_by(DailySession.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        session.scalars(
            select(QuizGenerationJob)
            .where(QuizGenerationJob.id.in_({row[1] for row in rows}))
            .order_by(QuizGenerationJob.id)
            .with_for_update()
        ).all()
        responses = select(QuizResponse.id).where(QuizResponse.item_id.in_({r[0] for r in rows}))
        session.scalars(
            select(GradingJob)
            .where(GradingJob.response_id.in_(responses))
            .order_by(GradingJob.id)
            .with_for_update()
        ).all()
        session.scalars(
            select(QuizItem)
            .where(QuizItem.id.in_({r[0] for r in rows}))
            .order_by(QuizItem.id)
            .with_for_update()
        ).all()
        accepted = session.scalars(
            select(QuizResponse)
            .where(QuizResponse.id.in_(responses))
            .order_by(QuizResponse.id)
            .with_for_update()
        ).all()
        response_by_item = {r.item_id: r for r in accepted}
        # Vault 잠금 안에서 영구효력만 재사용합니다. 시간 의존 availability에는 쓰지 않습니다.
        claim_cache = {}
        affected = [
            (row[0], use.permanent_reason)
            for row in rows
            if (
                use := item_knowledge_use(session, row[0], _claim_cache=claim_cache)
            ).permanent_reason
        ]
        if not affected:
            return
        now = _now(session)
        for daily in dailies:
            close_abandoned_session(session, daily, now)
        for item_id, reason in affected:
            session.execute(
                update(QuizItem)
                .where(QuizItem.id == item_id)
                .values(invalidated_at=now, invalidation_reason=reason)
            )
            if response := response_by_item.get(item_id):
                record_invalidated_outcome(session, response.id)
