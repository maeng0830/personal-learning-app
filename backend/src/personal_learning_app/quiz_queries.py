"""브라우저에 필요한 공개 정보만 명시적으로 구성합니다. 조회는 상태를 쓰지 않습니다."""

from sqlalchemy import select

from personal_learning_app.learning_models import (
    DailySession,
    GradingJob,
    GradingOutcome,
    LearningControl,
    LearningEvent,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.quiz_knowledge import item_knowledge_use
from personal_learning_app.quiz_progress import progress_summary, public_session_rows
from personal_learning_app.quiz_storage import QuizStorageError


def session_view(session, daily, now, *, include_questions=False):
    rows = public_session_rows(session, daily)
    result = dict(
        id=daily.id,
        session_date=daily.session_date,
        deadline_at=daily.deadline_at,
        generation_status=daily.generation_status,
        planned_count=daily.planned_count,
        published_at=daily.published_at,
        closed_reason=daily.closed_reason,
        **progress_summary(session, daily, now, rows),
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


def response_status(session, response):
    outcome = session.scalar(
        select(GradingOutcome).where(GradingOutcome.response_id == response.id)
    )
    job = session.scalar(select(GradingJob).where(GradingJob.response_id == response.id))
    control = session.get(LearningControl, 1, populate_existing=True)
    item = session.get(QuizItem, response.item_id, populate_existing=True)
    grading = (
        outcome.status
        if outcome
        else (
            "RETRY_WAIT"
            if job and job.status == "RETRY_WAIT"
            else "BLOCKED_BY_RECOVERY"
            if job and job.status == "BLOCKED_BY_RECOVERY"
            else "PENDING"
        )
    )
    if item.invalidated_at is not None:
        learning = "EXCLUDED"
    elif outcome is None:
        learning = "PENDING_GRADING"
    elif outcome.status != "GRADED":
        learning = "NOT_APPLICABLE"
    elif control.recovery_required:
        learning = "RECOVERY_REQUIRED"
    else:
        version = session.scalar(
            select(LearningEvent.source_version).where(
                LearningEvent.response_id == response.id, LearningEvent.event_type == "GRADED"
            )
        )
        learning = (
            "PENDING"
            if (
                version is None
                or control.projection_rebuild_required
                or control.published_source_version < version
            )
            else "APPLIED"
        )
    return dict(
        response_id=response.id,
        submission_status="SAVED",
        grading_status=grading,
        learning_status=learning,
    )


def item_result_view(session, item_id):
    row = session.execute(
        select(QuizItem, QuizResponse, GradingOutcome)
        .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
        .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
        .join(DailySession, DailySession.id == QuizGenerationJob.session_id)
        .outerjoin(QuizResponse, QuizResponse.item_id == QuizItem.id)
        .outerjoin(GradingOutcome, GradingOutcome.response_id == QuizResponse.id)
        .where(
            QuizItem.id == item_id,
            QuizSlot.status == "VALIDATED",
            DailySession.published_at.is_not(None),
        )
    ).one_or_none()
    if row is None:
        raise QuizStorageError("ITEM_NOT_FOUND")
    item, response, outcome = row
    if response is None:
        raise QuizStorageError("RESULT_NOT_AVAILABLE")
    use = item_knowledge_use(session, item.id)
    invalid = item.invalidated_at is not None or use.permanent_reason is not None
    result = dict(
        item_id=item.id,
        question_version=item.version,
        answer=response.answer,
        confidence=response.confidence,
        accepted_at=response.accepted_at,
        availability="INVALIDATED"
        if invalid
        else "AVAILABLE"
        if use.available
        else "PAUSED_BY_KNOWLEDGE",
        reasons=use.reasons,
        **response_status(session, response),
        score=None,
        max_score=None,
    )
    if item.format == "MCQ":
        # 보기를 숨긴 문항도 제출 당시 선택한 번호는 확인할 수 있습니다.
        numbers = {
            choice["choice_id"]: number
            for number, choice in enumerate(response.input_snapshot["item"]["choices"], start=1)
        }
        result["answer_choice_number"] = numbers[response.answer["choice_id"]]
    if invalid:
        result["grading_status"] = "INVALIDATED"
        result["learning_status"] = "EXCLUDED"
        return result
    # 수락 뒤의 일시 차단/단순 만료는 원래 결과를 바꾸지 않습니다.
    if outcome is not None:
        result.update(
            score=outcome.score,
            max_score=outcome.max_score,
            feedback=outcome.feedback,
            reason=outcome.reason,
            correct_choice_id=None,
        )
        if item.format == "MCQ":
            result["correct_choice_id"] = response.input_snapshot["item"]["correct_choice_id"]
            result["correct_choice_number"] = numbers[result["correct_choice_id"]]
        else:
            result["rubric"] = response.input_snapshot["item"]["rubric"]
            if outcome.data["result"] is not None:
                output = outcome.data["result"]["output"]
                result["assessments"] = [
                    dict(
                        criterion_id=a["criterion_id"],
                        awarded_points=a["awarded_points"],
                        feedback=a["feedback"],
                    )
                    for a in output["assessments"]
                ]
                result["error_claims"] = output["error_claims"]
        result["explanation"] = response.input_snapshot["item"]["explanation"]
        result["claims"] = [
            dict(
                claim_id=c["claim"]["claim_id"],
                statement=c["claim"]["statement"],
                qualifiers=c["claim"]["qualifiers"],
                verification=c["claim"]["verification"],
            )
            for c in response.input_snapshot["claims"]
        ]
    return result


def session_result_view(session, daily, now):
    result = session_view(session, daily, now)
    rows = (
        session.execute(
            select(GradingOutcome.score, GradingOutcome.max_score)
            .join(QuizResponse, QuizResponse.id == GradingOutcome.response_id)
            .join(QuizItem, QuizItem.id == QuizResponse.item_id)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .where(
                QuizGenerationJob.session_id == daily.id,
                QuizSlot.status == "VALIDATED",
                QuizItem.invalidated_at.is_(None),
                GradingOutcome.status == "GRADED",
            )
        ).all()
        if daily.published_at is not None
        else []
    )
    result.update(
        graded_count=len(rows),
        unanswered_count=result["valid_count"] - result["answered_count"],
        total_score=sum(row.score for row in rows) if rows else None,
        total_max_score=sum(row.max_score for row in rows) if rows else None,
    )
    control = session.get(LearningControl, 1, populate_existing=True)
    result["learning_pending"] = (
        control.projection_rebuild_required
        or control.source_version != control.published_source_version
    )
    result["recovery_required"] = control.recovery_required
    return result
