"""고정 계획의 비공개 슬롯·문항을 저장합니다. 공개·현재 출제 허가는 별도입니다."""

import json
from dataclasses import dataclass
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import insert, select, tuple_, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_models import KnowledgeClaimVersion
from personal_learning_app.learning_llm import validate_slot_item
from personal_learning_app.learning_models import (
    DailySession,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizSlot,
)
from personal_learning_app.learning_storage import ensure_generation_recipe, ensure_learning_unit
from personal_learning_app.quiz import GenerationPlan, session_window
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    _require_flushed_quiz_state,
)


@dataclass(frozen=True)
class StoredQuizItem:
    item: QuizItem
    claims: tuple[QuizItemClaim, ...]


def get_generation_slots(session: Session, job_id: UUID) -> tuple[QuizSlot, ...]:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return tuple(
            session.scalars(
                select(QuizSlot)
                .where(QuizSlot.generation_job_id == job_id)
                .order_by(QuizSlot.slot_no)
                .execution_options(populate_existing=True)
            )
        )


def get_quiz_item(session: Session, item_id: UUID) -> StoredQuizItem | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        rows = session.execute(
            select(QuizItem, QuizItemClaim)
            .outerjoin(QuizItemClaim, QuizItemClaim.item_id == QuizItem.id)
            .where(QuizItem.id == item_id)
            .order_by(QuizItemClaim.vault_id, QuizItemClaim.claim_id)
            .execution_options(populate_existing=True)
        ).all()
    if not rows:
        return None
    return StoredQuizItem(rows[0][0], tuple(row[1] for row in rows if row[1] is not None))


def _check_date(session: Session, daily: DailySession) -> None:
    if session_window(_now(session))[0] != daily.session_date:
        raise QuizStorageError("DATE_CHANGED")


def _lock_generation_context(session: Session, job_id: UUID):
    control = _lock_control(session)
    if control.recovery_required:
        raise QuizStorageError("RECOVERY_REQUIRED")
    if (
        control.projection_rebuild_required
        or control.source_version != control.published_source_version
    ):
        raise QuizStorageError("LEARNING_STATE_PENDING")
    daily = session.scalar(
        select(DailySession)
        .join(QuizGenerationJob, QuizGenerationJob.session_id == DailySession.id)
        .where(QuizGenerationJob.id == job_id)
        .with_for_update(of=DailySession)
        .execution_options(populate_existing=True)
    )
    if daily is None:
        raise QuizStorageError("JOB_NOT_FOUND")
    job = session.scalar(
        select(QuizGenerationJob)
        .where(QuizGenerationJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return control, daily, job


def _check_generation(session: Session, daily: DailySession, job: QuizGenerationJob):
    if daily.status != "PLANNED" or daily.published_at is not None:
        raise QuizStorageError("SESSION_CLOSED")
    if job.status not in {"QUEUED", "RUNNING", "RETRY_WAIT"}:
        raise QuizStorageError("JOB_NOT_WRITABLE")
    _check_date(session, daily)
    try:
        plan = GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
        if (
            session_window(plan.selected_at)[0] != daily.session_date
            or len(plan.slots) != daily.planned_count
        ):
            raise ValueError("Plan does not match session")
    except ValidationError, ValueError, TypeError:
        raise QuizStorageError("GENERATION_PLAN_INVALID") from None
    return plan


def _lock_generation(session: Session, job_id: UUID):
    control, daily, job = _lock_generation_context(session, job_id)
    return control, daily, job, _check_generation(session, daily, job)


def _check_claim_versions(session: Session, plan: GenerationPlan) -> None:
    contexts = {}
    for slot in plan.slots:
        for context in slot.claims:
            key = context.import_id, context.vault_id, context.claim.claim_id
            if key in contexts and contexts[key] != context:
                raise QuizStorageError("CLAIM_SNAPSHOT_MISMATCH")
            contexts[key] = context
    table = KnowledgeClaimVersion.__table__
    rows = (
        session.execute(
            select(table).where(
                tuple_(table.c.import_id, table.c.vault_id, table.c.claim_id).in_(contexts)
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(contexts):
        raise QuizStorageError("CLAIM_SNAPSHOT_MISMATCH")
    for row in rows:
        context = contexts[(row["import_id"], row["vault_id"], row["claim_id"])]
        claim = context.claim
        if (
            row["data"] != claim.model_dump(mode="json")
            or row["concept_id"] != claim.concept_id
            or row["content_hash"] != claim.claim_content_hash
            or row["verification_revision"] != claim.verification.revision
        ):
            raise QuizStorageError("CLAIM_SNAPSHOT_MISMATCH")


def ensure_generation_slots(session: Session, job_id: UUID) -> tuple[QuizSlot, ...]:
    require_transaction(session)
    with session.no_autoflush:
        _, daily, _, plan = _lock_generation(session, job_id)
        _check_claim_versions(session, plan)
        existing = {slot.slot_no: slot for slot in get_generation_slots(session, job_id)}
        if existing.keys() - {slot.slot_no for slot in plan.slots}:
            raise QuizStorageError("SLOT_PLAN_MISMATCH")
        for selected in plan.slots:
            unit = ensure_learning_unit(session, selected.unit)
            recipe = ensure_generation_recipe(session, selected.recipe)
            snapshot = selected.model_dump(mode="json")
            old = existing.get(selected.slot_no)
            if old is not None:
                if (
                    old.unit_id != unit.id
                    or old.recipe_id != recipe.id
                    or old.input_snapshot != snapshot
                ):
                    raise QuizStorageError("SLOT_PLAN_MISMATCH")
                continue
            session.execute(
                insert(QuizSlot).values(
                    id=uuid4(),
                    generation_job_id=job_id,
                    slot_no=selected.slot_no,
                    unit_id=unit.id,
                    recipe_id=recipe.id,
                    input_snapshot=snapshot,
                )
            )
        _check_date(session, daily)
        return get_generation_slots(session, job_id)


def _check_execution(session, control, job, execution_token, recovery_epoch) -> None:
    if (
        job.status != "RUNNING"
        or job.execution_token != execution_token
        or execution_token is None
        or job.lease_expires_at is None
        or job.lease_expires_at <= _now(session)
        or job.recovery_epoch != recovery_epoch
        or control.recovery_epoch != recovery_epoch
    ):
        raise QuizStorageError("EXECUTION_REPLACED")


def store_generated_item(
    session: Session,
    job_id: UUID,
    slot_no: int,
    value: object,
    *,
    execution_token: UUID,
    recovery_epoch: UUID | None,
) -> StoredQuizItem:
    require_transaction(session)
    with session.no_autoflush:
        control, daily, job, plan = _lock_generation(session, job_id)
        _check_execution(session, control, job, execution_token, recovery_epoch)
        selected = next((slot for slot in plan.slots if slot.slot_no == slot_no), None)
        if selected is None:
            raise QuizStorageError("SLOT_NOT_FOUND")
        slot = session.scalar(
            select(QuizSlot)
            .where(QuizSlot.generation_job_id == job_id, QuizSlot.slot_no == slot_no)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if slot is None:
            raise QuizStorageError("SLOT_NOT_FOUND")
        if slot.input_snapshot != selected.model_dump(mode="json"):
            raise QuizStorageError("SLOT_PLAN_MISMATCH")
        try:
            data = validate_slot_item(selected, value).model_dump(mode="json")
        except ValidationError, ValueError:
            raise QuizStorageError("INVALID_ITEM") from None
        item = session.scalar(
            select(QuizItem)
            .where(QuizItem.slot_id == slot.id)
            .execution_options(populate_existing=True)
        )
        parameters = plan.parameters.model_dump(mode="json")
        if item is not None:
            if (
                item.data != data
                or item.parameters_snapshot != parameters
                or item.estimated_b != selected.item_estimated_b
            ):
                raise QuizStorageError("ITEM_CONFLICT")
            if slot.status != "VALIDATED":
                raise QuizStorageError("SLOT_PLAN_MISMATCH")
        else:
            if slot.status not in {"PENDING", "GENERATING"}:
                raise QuizStorageError("SLOT_CLOSED")
            _check_claim_versions(session, plan)
            item = session.scalar(
                insert(QuizItem)
                .values(
                    id=uuid4(),
                    slot_id=slot.id,
                    format=data["format"],
                    estimated_b=selected.item_estimated_b,
                    data=data,
                    parameters_snapshot=parameters,
                )
                .returning(QuizItem)
            )
            session.execute(
                insert(QuizItemClaim),
                [
                    dict(
                        item_id=item.id,
                        vault_id=context.vault_id,
                        claim_id=context.claim.claim_id,
                        import_id=context.import_id,
                        content_hash=context.claim.claim_content_hash,
                        verification_revision=context.claim.verification.revision,
                        claim_snapshot=context.claim.model_dump(mode="json"),
                    )
                    for context in selected.claims
                ],
            )
            session.execute(
                update(QuizSlot).where(QuizSlot.id == slot.id).values(status="VALIDATED")
            )
        _check_date(session, daily)
        _check_execution(session, control, job, execution_token, recovery_epoch)
        return get_quiz_item(session, item.id)
