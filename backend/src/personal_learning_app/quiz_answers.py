"""답변 수락과 처리 상태를 연결합니다. 외부 호출은 영속 실행기가 담당합니다."""

from sqlalchemy import select

from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.learning_models import (
    DailySession,
    LearningControl,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.llm_execution import configured_execution, require_enabled
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_grading_storage import store_subjective_response
from personal_learning_app.quiz_knowledge import require_item_knowledge
from personal_learning_app.quiz_outcome_storage import store_mcq_response
from personal_learning_app.quiz_progress import refresh_response_progress
from personal_learning_app.quiz_storage import QuizStorageError, _lock_control, _now


def accept_answer(session, item_id, submission):
    lock_knowledge_state(session)
    _lock_control(session)
    existing = session.scalar(
        select(QuizResponse).where(QuizResponse.submission_key == submission.submission_key)
    )
    if submission.answer.format == "MCQ":
        outcome = store_mcq_response(session, item_id, submission)
        response = session.get(QuizResponse, outcome.response_id)
    else:
        backend = session.scalar(
            select(QuizGenerationJob.input_snapshot["execution_backend"].astext)
            .join(QuizSlot, QuizSlot.generation_job_id == QuizGenerationJob.id)
            .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
            .where(QuizItem.id == item_id)
        )
        execution = None
        if backend == "OPENAI" and existing is None:
            try:
                execution = configured_execution(session, "SUBJECTIVE_GRADING")
                require_enabled(execution)
            except QuizStorageError:
                backend, execution = "UNCONFIGURED", None
        stored = store_subjective_response(
            session,
            item_id,
            submission,
            execution_backend=backend,
            execution=execution,
            prompt_version="subjective-grading-v1",
        )
        response = stored.response
    created = existing is None
    if created:
        refresh_response_progress(session, response.id, _now(session))
    return response, created


def check_answer_commit(session, response):
    row = session.execute(
        select(DailySession, QuizItem, QuizSlot)
        .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
        .join(QuizSlot, QuizSlot.generation_job_id == QuizGenerationJob.id)
        .join(QuizItem, QuizItem.slot_id == QuizSlot.id)
        .where(QuizItem.id == response.item_id)
        .execution_options(populate_existing=True)
    ).one()
    daily, item, slot = row
    now = _now(session)
    if session_window(now)[0] != daily.session_date or now >= daily.deadline_at:
        raise QuizStorageError("DATE_CHANGED")
    if session.get(LearningControl, 1, populate_existing=True).recovery_required:
        raise QuizStorageError("RECOVERY_REQUIRED")
    if daily.published_at is None or slot.status != "VALIDATED" or item.invalidated_at is not None:
        raise QuizStorageError("SESSION_CLOSED")
    require_item_knowledge(session, item.id)
