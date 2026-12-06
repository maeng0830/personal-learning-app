"""비공개 생성 결과를 검사하고 세션과 작업을 한 트랜잭션으로 마감합니다."""

import json
import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import (
    DailySession,
    GenerationRequestSlot,
    QuizGenerationJob,
    QuizItem,
    QuizSlot,
)
from personal_learning_app.quiz_generation_execution import GenerationExecutionClaim
from personal_learning_app.quiz_generation_requests import _last_attempt, _load_request, _result
from personal_learning_app.quiz_generation_retry import _inspect
from personal_learning_app.quiz_generation_service import (
    CALL_COMMIT_MARGIN_SECONDS,
    SCRIPTED_CALL_TIMEOUT_SECONDS,
    _check_current_knowledge,
    _context,
)
from personal_learning_app.quiz_item_storage import (
    _check_date,
    _lock_generation_context,
    get_quiz_item,
    store_generated_item,
)
from personal_learning_app.quiz_storage import QuizStorageError, _now


@dataclass(frozen=True)
class GenerationFinalization:
    job_id: UUID
    session_id: UUID
    generation_status: str
    item_ids: tuple[UUID, ...]
    closed_reason: str | None


def question_fingerprint(value: dict) -> str:
    """보기 순서·ID·정답을 제외하고 정규화한 질문과 보기 본문을 비교합니다."""

    def normalized(text):
        return " ".join(unicodedata.normalize("NFKC", text).casefold().split())

    content = [
        normalized(value["question"]),
        sorted(normalized(choice["text"]) for choice in value.get("choices", [])),
    ]
    return sha256(json.dumps(content, ensure_ascii=False).encode("utf-8")).hexdigest()


def _check_drafts(session, claim, plan):
    slots = session.scalars(
        select(QuizSlot)
        .where(QuizSlot.generation_job_id == claim.job_id, QuizSlot.status == "VALIDATED")
        .order_by(QuizSlot.slot_no)
    ).all()
    items, results = [], {}
    for slot in slots:
        item_id = session.scalar(select(QuizItem.id).where(QuizItem.slot_id == slot.id))
        stored = get_quiz_item(session, item_id) if item_id else None
        if stored is None or stored.item.invalidated_at is not None:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        item = stored.item
        link = session.scalar(
            select(GenerationRequestSlot)
            .where(GenerationRequestSlot.slot_id == slot.id)
            .order_by(GenerationRequestSlot.quality_round.desc())
            .limit(1)
        )
        if link is None:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        if link.request_id not in results:
            request = _load_request(session, claim.job_id, plan, link.request_id)
            last = _last_attempt(session, link.request_id)
            if (
                last is not None
                and last.status == "STARTED"
                and last.execution_token == claim.execution_token
            ):
                raise QuizStorageError("GENERATION_NOT_COMPLETE")
            if last is None or last.status != "RESPONDED":
                raise QuizStorageError("GENERATION_DRAFT_PENDING")
            results[link.request_id] = {
                value["slot_no"]: value for value in _result(request, last.result)["items"]
            }
        if results[link.request_id].get(slot.slot_no) != item.data:
            raise QuizStorageError("GENERATION_DRAFT_PENDING")
        # 기존 저장 함수의 멱등 분기로 형식·난도·고정 파라미터를 재검사합니다.
        store_generated_item(
            session,
            claim.job_id,
            slot.slot_no,
            item.data,
            execution_token=claim.execution_token,
            recovery_epoch=claim.recovery_epoch,
        )
        selected = next(s for s in plan.slots if s.slot_no == slot.slot_no)
        expected = {
            (c.vault_id, c.claim.claim_id): (
                c.import_id,
                c.claim.claim_content_hash,
                c.claim.verification.revision,
                c.claim.model_dump(mode="json"),
            )
            for c in selected.claims
        }
        actual = {
            (c.vault_id, c.claim_id): (
                c.import_id,
                c.content_hash,
                c.verification_revision,
                c.claim_snapshot,
            )
            for c in stored.claims
        }
        if actual != expected or item.format != selected.recipe.format or item.version != 1:
            raise QuizStorageError("ITEM_SNAPSHOT_INVALID")
        items.append(item)
    if not items:
        return (), None
    numbers = {slot.slot_no for slot in slots}
    publication_plan = plan.model_copy(
        update={"slots": tuple(s for s in plan.slots if s.slot_no in numbers)}
    )
    _check_current_knowledge(session, publication_plan)
    recent = session.scalars(
        select(QuizItem.data)
        .join(QuizSlot, QuizSlot.id == QuizItem.slot_id)
        .join(QuizGenerationJob, QuizGenerationJob.id == QuizSlot.generation_job_id)
        .join(DailySession, DailySession.id == QuizGenerationJob.session_id)
        .where(
            DailySession.published_at > _now(session) - timedelta(days=30),
            QuizSlot.status == "VALIDATED",
            QuizGenerationJob.id != claim.job_id,
        )
    )
    seen = {question_fingerprint(value) for value in recent}
    for item in items:
        fingerprint = question_fingerprint(item.data)
        if fingerprint in seen:
            raise QuizStorageError("GENERATION_QUALITY_PENDING")
        seen.add(fingerprint)
    return tuple(item.id for item in items), publication_plan


def finalize_generation(
    session: Session, claim: GenerationExecutionClaim
) -> GenerationFinalization:
    """현재 점유자의 완료/시간 부족만 마감합니다. 오류 시 전체 rollback합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, plan = _context(session, claim)
        result = _inspect(session, claim, job, plan)
        window = timedelta(seconds=SCRIPTED_CALL_TIMEOUT_SECONDS + CALL_COMMIT_MARGIN_SECONDS)
        due = max(_now(session), job.next_run_at, result.next_run_at or job.next_run_at)
        if result.action == "IN_PROGRESS" or (
            result.action != "COMPLETE" and due + window <= daily.deadline_at
        ):
            raise QuizStorageError("GENERATION_NOT_COMPLETE")
        item_ids, publication_plan = _check_drafts(session, claim, plan)
        now, lease = _now(session), job.lease_expires_at
        if item_ids:
            status = "READY" if len(item_ids) == daily.planned_count else "PARTIAL"
            progress, reason = "READY", None
        else:
            status, progress = "FAILED", "FAILED"
            reason = (
                "GENERATION_EXHAUSTED" if result.action == "COMPLETE" else "GENERATION_DEADLINE"
            )
        session.execute(
            update(QuizSlot)
            .where(
                QuizSlot.generation_job_id == job.id, QuizSlot.status.in_(("PENDING", "GENERATING"))
            )
            .values(status="EXCLUDED")
        )
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily.id)
            .values(
                status=progress,
                generation_status=status,
                published_at=now if item_ids else None,
                closed_at=None if item_ids else now,
                closed_reason=reason,
            )
        )
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(
                status="SUCCEEDED" if item_ids else "FAILED",
                execution_token=None,
                lease_expires_at=None,
            )
        )
        # 쓰기 후에도 공개할 전체 근거와 날짜·기존 lease를 다시 검사합니다.
        if item_ids:
            _check_current_knowledge(session, publication_plan)
        _check_date(session, daily)
        if _now(session) >= lease:
            raise QuizStorageError("EXECUTION_REPLACED")
        return GenerationFinalization(job.id, daily.id, status, item_ids, reason)


def expire_generation(session: Session, job_id: UUID) -> GenerationFinalization:
    """전날 이전의 미공개 생성만 명시적으로 종료하고 원본과 시도 이력을 보존합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job = _lock_generation_context(session, job_id)
        if job.recovery_epoch != control.recovery_epoch or job.status == "BLOCKED_BY_RECOVERY":
            raise QuizStorageError("EXECUTION_REPLACED")
        if daily.published_at is not None or daily.status != "PLANNED":
            raise QuizStorageError("SESSION_CLOSED")
        if job.status not in {"QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_BUDGET"}:
            raise QuizStorageError("JOB_NOT_WRITABLE")
        if daily.generation_status != job.status:
            raise QuizStorageError("SESSION_STATE_CONFLICT")
        now = _now(session)
        if now < daily.deadline_at:
            raise QuizStorageError("GENERATION_NOT_EXPIRED")
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job.id)
            .values(
                status="EXPIRED",
                execution_token=None,
                lease_expires_at=None,
            )
        )
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily.id)
            .values(
                status="ABANDONED",
                generation_status="EXPIRED",
                closed_at=daily.deadline_at,
                closed_reason="GENERATION_EXPIRED",
            )
        )
        return GenerationFinalization(job.id, daily.id, "EXPIRED", (), "GENERATION_EXPIRED")
