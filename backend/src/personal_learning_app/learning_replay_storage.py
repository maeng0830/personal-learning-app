"""재계산 필요를 영속 작업으로 묶습니다. 점유·계산·게시·재개는 후속 단계입니다."""

from uuid import UUID, uuid4

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from personal_learning_app.db import require_transaction
from personal_learning_app.learning_models import LearningReplayJob
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    _now,
    _require_flushed_quiz_state,
)

UNFINISHED_REPLAY_STATES = ("QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY")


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
                or control.recovery_required != (active.status == "BLOCKED_BY_RECOVERY")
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
