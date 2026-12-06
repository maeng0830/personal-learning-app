"""생성 결과와 공개 직전 검사에서 같은 질문·노출 규칙을 사용합니다."""

import json
import unicodedata
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_llm import GenerationResult, QuizGenerationRequest, SlotFailure
from personal_learning_app.learning_models import (
    DailySession,
    QuizGenerationJob,
    QuizItem,
    QuizSlot,
)
from personal_learning_app.quiz_generation_requests import _result
from personal_learning_app.quiz_storage import _require_flushed_quiz_state


def question_fingerprint(value: dict) -> str:
    """보기 순서·ID·정답을 제외하고 정규화한 질문과 보기 본문을 비교합니다."""

    def normalized(text):
        return " ".join(unicodedata.normalize("NFKC", text).casefold().split())

    content = [
        normalized(value["question"]),
        sorted(normalized(choice["text"]) for choice in value.get("choices", [])),
    ]
    return sha256(json.dumps(content, ensure_ascii=False).encode("utf-8")).hexdigest()


def recent_question_fingerprints(session: Session, job_id: UUID, now: datetime) -> set[str]:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        recent = session.scalars(
            select(QuizItem.data)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
            .join(DailySession, DailySession.id == QuizGenerationJob.session_id)
            .where(
                DailySession.published_at > now - timedelta(days=30),
                QuizSlot.status == "VALIDATED",
                QuizGenerationJob.id != job_id,
            )
        )
        return {question_fingerprint(value) for value in recent}


def filter_generation_quality(
    session: Session,
    job_id: UUID,
    request: QuizGenerationRequest,
    value: GenerationResult,
    now: datetime,
) -> GenerationResult:
    """현재 지식/control/job 잠금 안에서 미확정 응답만 판정합니다."""
    require_transaction(session)
    canonical = _result(request, value)
    seen = recent_question_fingerprints(session, job_id, now)
    with session.no_autoflush:
        drafts = session.scalars(
            select(QuizItem.data)
            .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
            .where(QuizSlot.generation_job_id == job_id, QuizSlot.status == "VALIDATED")
        )
        seen.update(question_fingerprint(item) for item in drafts)
    accepted, failures = set(), list(value.failures)
    for item in sorted(canonical["items"], key=lambda item: item["slot_no"]):
        fingerprint = question_fingerprint(item)
        if fingerprint in seen:
            failures.append(SlotFailure(slot_no=item["slot_no"], code="INVALID_ITEM"))
        else:
            accepted.add(item["slot_no"])
            seen.add(fingerprint)
    return GenerationResult(
        items=tuple(
            item
            for item in sorted(value.items, key=lambda item: item.slot_no)
            if item.slot_no in accepted
        ),
        failures=tuple(sorted(failures, key=lambda failure: failure.slot_no)),
        usage=value.usage,
    )
