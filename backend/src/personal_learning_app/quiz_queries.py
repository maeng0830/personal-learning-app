"""브라우저에 필요한 공개 정보만 명시적으로 구성합니다. 조회는 상태를 쓰지 않습니다."""

from sqlalchemy import select

from personal_learning_app.learning_models import (
    GradingOutcome,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz_knowledge import item_knowledge_use
from personal_learning_app.quiz_progress import abandoned_at_deadline


def session_view(session, daily, now, *, include_questions=False):
    rows = []
    if daily.published_at is not None:
        rows = session.execute(
            select(QuizItem, QuizSlot.slot_no, QuizResponse.id, GradingOutcome.status)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .outerjoin(QuizResponse, QuizResponse.item_id == QuizItem.id)
            .outerjoin(GradingOutcome, GradingOutcome.response_id == QuizResponse.id)
            .where(QuizGenerationJob.session_id == daily.id, QuizSlot.status == "VALIDATED")
            .order_by(QuizSlot.slot_no)
        ).all()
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
        elif ungraded:
            progress = "COMPLETED_WITH_UNGRADED"
        else:
            progress = "COMPLETED"
    elif now >= daily.deadline_at and daily.status == "PLANNED":
        progress = "ABANDONED"
    result = dict(
        id=daily.id,
        session_date=daily.session_date,
        deadline_at=daily.deadline_at,
        generation_status=daily.generation_status,
        progress=progress,
        planned_count=daily.planned_count,
        published_count=len(rows),
        valid_count=len(valid),
        answered_count=answered,
        pending_grading_count=pending,
        ungraded_count=ungraded,
        published_at=daily.published_at,
        closed_reason=daily.closed_reason,
    )
    if include_questions:
        questions = []
        for item, slot_no, response_id, _ in rows:
            use = item_knowledge_use(session, item.id)
            availability = (
                "INVALIDATED"
                if item.invalidated_at is not None or use.permanent_reason
                else "AVAILABLE"
                if use.available
                else "PAUSED_BY_KNOWLEDGE"
            )
            question = dict(
                id=item.id,
                question_version=item.version,
                slot_no=slot_no,
                format=item.format,
                answered=response_id is not None,
                availability=availability,
                reasons=use.reasons,
                question=None,
            )
            if availability == "AVAILABLE":
                question["question"] = item.data["question"]
                if item.format == "MCQ":
                    question["choices"] = [
                        {"choice_id": choice["choice_id"], "text": choice["text"]}
                        for choice in item.data["choices"]
                    ]
            questions.append(question)
        result["items"] = questions
    return result
