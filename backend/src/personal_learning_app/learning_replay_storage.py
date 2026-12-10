"""재계산 작업의 등록·점유·lease와 복원 보류를 관리합니다. 계산·게시는 별도입니다."""

from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning_models import LearningReplayJob
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    _require_flushed_quiz_state,
)

UNFINISHED_REPLAY_STATES = ("QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY")
REPLAY_LEASE = timedelta(seconds=60)


@dataclass(frozen=True)
class ReplayKnowledgeHead:
    vault_id: str
    scope_key: str
    import_id: UUID | None


@dataclass(frozen=True)
class LearningReplayClaim:
    job_id: UUID
    execution_token: UUID = field(repr=False)
    target_source_version: int
    recovery_epoch: UUID | None
    knowledge_heads: tuple[ReplayKnowledgeHead, ...]


def _knowledge_heads(session):
    return tuple(
        ReplayKnowledgeHead(*row)
        for row in session.execute(
            select(
                KnowledgeScope.vault_id, KnowledgeScope.scope_key, KnowledgeScope.current_import_id
            ).order_by(KnowledgeScope.vault_id, KnowledgeScope.scope_key)
        )
    )


def _recovery_heads(session):
    return [
        dict(
            vault_id=h.vault_id,
            scope_key=h.scope_key,
            import_id=str(h.import_id) if h.import_id else None,
        )
        for h in _knowledge_heads(session)
    ]


def _lock_replay(session, job_id):
    control = _lock_control(session)
    job = session.scalar(
        select(LearningReplayJob)
        .where(LearningReplayJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise QuizStorageError("JOB_NOT_FOUND")
    if control.recovery_required:
        raise QuizStorageError("RECOVERY_REQUIRED")
    if job.recovery_epoch != control.recovery_epoch or job.status == "BLOCKED_BY_RECOVERY":
        raise QuizStorageError("REPLAY_STATE_CONFLICT")
    return control, job


def _check_replay_execution(session, control, job, claim):
    if control.recovery_required:
        raise QuizStorageError("RECOVERY_REQUIRED")
    if (
        job is None
        or job.status != "RUNNING"
        or job.id != claim.job_id
        or job.execution_token != claim.execution_token
        or job.target_source_version != claim.target_source_version
        or job.recovery_epoch != claim.recovery_epoch
        or control.recovery_epoch != claim.recovery_epoch
        or job.lease_expires_at <= _now(session)
    ):
        raise QuizStorageError("EXECUTION_REPLACED")


def claim_learning_replay(session: Session, job_id: UUID) -> LearningReplayClaim | None:
    require_transaction(session)
    with session.no_autoflush:
        control, job = _lock_replay(session, job_id)
        now = _now(session)
        if job.status not in {"QUEUED", "RETRY_WAIT", "RUNNING"}:
            return None
        if job.status == "RUNNING":
            if job.lease_expires_at > now:
                return None
        elif job.next_run_at > now:
            return None
        if (
            not control.projection_rebuild_required
            and control.source_version == control.published_source_version
        ):
            return None
        if (
            job.target_source_version is not None
            and job.target_source_version > control.source_version
        ):
            raise QuizStorageError("REPLAY_STATE_CONFLICT")
        claim = LearningReplayClaim(
            job.id,
            uuid4(),
            control.source_version,
            control.recovery_epoch,
            _knowledge_heads(session),
        )
        deadline = now + REPLAY_LEASE
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == job.id)
            .values(
                status="RUNNING",
                execution_token=claim.execution_token,
                target_source_version=claim.target_source_version,
                recovery_heads=_recovery_heads(session)
                if control.recovery_epoch
                else job.recovery_heads,
                lease_expires_at=deadline,
            )
        )
        if _now(session) >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
        return claim


def renew_learning_replay(session: Session, claim: LearningReplayClaim):
    require_transaction(session)
    with session.no_autoflush:
        control, job = _lock_replay(session, claim.job_id)
        _check_replay_execution(session, control, job, claim)
        previous_deadline = job.lease_expires_at
        deadline = _now(session) + REPLAY_LEASE
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == job.id)
            .values(lease_expires_at=deadline)
        )
        if _now(session) >= previous_deadline:
            raise QuizStorageError("EXECUTION_REPLACED")
        return deadline


def release_learning_replay(session: Session, claim: LearningReplayClaim) -> None:
    """같은 작업을 재시도 대기로 돌리고 기존 다음 실행 시각을 보존합니다."""
    require_transaction(session)
    with session.no_autoflush:
        control, job = _lock_replay(session, claim.job_id)
        _check_replay_execution(session, control, job, claim)
        deadline = job.lease_expires_at
        session.execute(
            update(LearningReplayJob)
            .where(LearningReplayJob.id == job.id)
            .values(status="RETRY_WAIT", execution_token=None, lease_expires_at=None)
        )
        if _now(session) >= deadline:
            raise QuizStorageError("EXECUTION_REPLACED")


def get_learning_replay_job(session: Session, job_id: UUID) -> LearningReplayJob | None:
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        return session.scalar(
            select(LearningReplayJob)
            .where(LearningReplayJob.id == job_id)
            .execution_options(populate_existing=True)
        )


def _active_job(session):
    # 요청 병합은 전역 행 잠금과 최신 source version을 사용하며 기존 job에 쓰지 않습니다.
    return session.execute(
        select(LearningReplayJob)
        .where(LearningReplayJob.status.in_(UNFINISHED_REPLAY_STATES))
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _request_learning_replay(session: Session) -> LearningReplayJob | None:
    require_transaction(session)
    with session.no_autoflush:
        control = _lock_control(session)
        if (
            not control.projection_rebuild_required
            and control.source_version == control.published_source_version
        ):
            return None
        active = _active_job(session)
        if active is not None:
            if (
                active.recovery_epoch != control.recovery_epoch
                or (control.recovery_required and active.status != "BLOCKED_BY_RECOVERY")
                or (
                    active.target_source_version is not None
                    and active.target_source_version > control.source_version
                )
            ):
                raise QuizStorageError("REPLAY_STATE_CONFLICT")
            return active
        # 같은 epoch의 최종 작업을 새로운 원인 없이 자동으로 되살리지 않습니다.
        previous = session.scalar(
            select(LearningReplayJob)
            .where(
                LearningReplayJob.target_source_version == control.source_version,
                LearningReplayJob.recovery_epoch.is_not_distinct_from(control.recovery_epoch),
                LearningReplayJob.status.in_(("SUCCEEDED", "FAILED", "CANCELLED")),
            )
            .order_by(LearningReplayJob.created_at.desc(), LearningReplayJob.id.desc())
            .limit(1)
        )
        if previous is not None:
            return previous
        held = control.recovery_required
        return session.scalar(
            insert(LearningReplayJob)
            .values(
                id=uuid4(),
                status="BLOCKED_BY_RECOVERY" if held else "QUEUED",
                recovery_epoch=control.recovery_epoch,
                recovery_previous_status="QUEUED" if held else None,
                next_run_at=_now(session),
            )
            .returning(LearningReplayJob)
        )


def _require_learning_replay(session: Session, source_version: int) -> None:
    require_transaction(session)
    with session.no_autoflush:
        _require_flushed_quiz_state(session)
        # 미완료 작업 하나가 모든 이벤트의 최신 source version을 처리할 필요를 나타냅니다.
        if _active_job(session) is not None:
            return
        recorded = session.scalar(
            select(LearningReplayJob.id)
            .where(
                LearningReplayJob.target_source_version >= source_version,
                LearningReplayJob.status.in_(("SUCCEEDED", "FAILED", "CANCELLED")),
            )
            .limit(1)
        )
        if recorded is None:
            raise QuizStorageError("REPLAY_JOB_MISSING")


def prepare_replay_restore(session: Session) -> int:
    require_transaction(session)
    with session.no_autoflush:
        control = _lock_control(session)
        if not control.recovery_required:
            raise QuizStorageError("RECOVERY_NOT_PREPARED")
        job = session.scalar(
            select(LearningReplayJob)
            .where(LearningReplayJob.status.in_(UNFINISHED_REPLAY_STATES))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            return 0
        newly_blocked = int(job.status != "BLOCKED_BY_RECOVERY")
        if newly_blocked:
            job.recovery_previous_status = job.status
        job.status = "BLOCKED_BY_RECOVERY"
        job.recovery_epoch = control.recovery_epoch
        job.execution_token = job.lease_expires_at = None
        session.flush()
        return newly_blocked
