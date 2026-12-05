from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import assert_prepared_preserves_data, database_state
from test_knowledge_storage import apply, document_for
from test_learning_event_storage import wait_for_control
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import quiz_generation_execution, quiz_item_storage
from personal_learning_app.learning_models import DailySession, LearningControl, QuizGenerationJob
from personal_learning_app.quiz_generation_execution import (
    claim_generation,
    release_generation,
    renew_generation,
)
from personal_learning_app.quiz_item_storage import ensure_generation_slots, store_generated_item
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def ready(prepared, monkeypatch):
    p = prepared
    monkeypatch.setattr(quiz_generation_execution, "_now", lambda _: p.now)
    monkeypatch.setattr(quiz_item_storage, "_now", lambda _: p.now)
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == p.job_id)
            .values(status="QUEUED", execution_token=None, lease_expires_at=None, next_run_at=p.now)
        )
        connection.execute(
            update(DailySession)
            .where(DailySession.id == p.daily_id)
            .values(generation_status="QUEUED")
        )
    return p


def claim(p):
    with Session(p.engine) as session, session.begin():
        return claim_generation(session, p.job_id)


def perform(p, ticket, operation):
    with Session(p.engine) as session, session.begin():
        return operation(session, ticket)


def test_claim_changes_only_job_and_generation_status_and_retains_fixed_input(ready):
    p = ready
    before = database_state(p.engine)
    ticket = claim(p)
    after = database_state(p.engine)
    job = after["quiz_generation_jobs"][0]
    assert job == before["quiz_generation_jobs"][0] | dict(
        status="RUNNING",
        execution_token=ticket.execution_token,
        lease_expires_at=p.now + timedelta(seconds=60),
    )
    assert after["daily_sessions"] == [
        before["daily_sessions"][0] | dict(generation_status="RUNNING")
    ]
    assert ticket.job_id == p.job_id and ticket.recovery_epoch is None
    assert str(ticket.execution_token) not in repr(ticket)
    with pytest.raises(FrozenInstanceError):
        ticket.execution_token = uuid4()
    assert {
        k: v for k, v in before.items() if k not in {"quiz_generation_jobs", "daily_sessions"}
    } == {k: v for k, v in after.items() if k not in {"quiz_generation_jobs", "daily_sessions"}}
    assert claim(p) is None and database_state(p.engine) == after


@pytest.mark.parametrize("status", ["QUEUED", "RETRY_WAIT"])
def test_retry_schedule_is_respected_and_never_reset(ready, status):
    p = ready
    future = p.now + timedelta(hours=1)
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(status=status, next_run_at=future))
        connection.execute(update(DailySession).values(generation_status=status))
    before = database_state(p.engine)
    assert claim(p) is None and database_state(p.engine) == before
    p.now = future
    assert claim(p) is not None
    assert database_state(p.engine)["quiz_generation_jobs"][0]["next_run_at"] == future


@pytest.mark.parametrize(
    "status",
    ["BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY", "SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"],
)
def test_blocked_and_final_jobs_are_never_resumed(ready, status):
    p = ready
    values = dict(status=status)
    if status == "BLOCKED_BY_RECOVERY":
        values.update(recovery_epoch=uuid4(), recovery_previous_status="QUEUED")
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(**values))
        if status == "SUCCEEDED":
            connection.execute(
                update(DailySession).values(
                    status="READY",
                    generation_status="READY",
                    published_at=p.now,
                )
            )
        elif status in {"FAILED", "CANCELLED", "EXPIRED"}:
            connection.execute(
                update(DailySession).values(
                    status="FAILED" if status == "FAILED" else "ABANDONED",
                    generation_status="FAILED" if status == "FAILED" else "EXPIRED",
                    closed_at=p.now,
                    closed_reason="TEST_FINAL",
                )
            )
        else:
            connection.execute(update(DailySession).values(generation_status=status))
            if status == "BLOCKED_BY_RECOVERY":
                connection.execute(
                    update(LearningControl).values(
                        recovery_epoch=values["recovery_epoch"],
                    )
                )
    before = database_state(p.engine)
    assert claim(p) is None and database_state(p.engine) == before


def test_restore_and_new_full_never_resume_a_generation_job(ready):
    p = ready
    claim(p)
    prepare_restore(p.engine)
    apply(p.engine, document_for(revision=43))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
        claim(p)
    assert database_state(p.engine) == before


def test_renew_release_and_reclaim_preserve_drafts_and_reject_old_results(ready):
    p = ready
    first = claim(p)
    with Session(p.engine) as session, session.begin():
        item_id = store_generated_item(
            session,
            p.job_id,
            1,
            p.output,
            execution_token=first.execution_token,
            recovery_epoch=first.recovery_epoch,
        ).item.id
    before = database_state(p.engine)
    p.now += timedelta(seconds=10)
    deadline = perform(p, first, renew_generation)
    assert deadline == p.now + timedelta(seconds=60)
    perform(p, first, release_generation)
    released = database_state(p.engine)
    assert released["quiz_generation_jobs"][0] == before["quiz_generation_jobs"][0] | dict(
        status="RETRY_WAIT",
        execution_token=None,
        lease_expires_at=None,
    )
    assert released["daily_sessions"][0]["generation_status"] == "RETRY_WAIT"
    second = claim(p)
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob).values(
                lease_expires_at=p.now - timedelta(seconds=1),
                next_run_at=p.now + timedelta(hours=1),
            )
        )
    latest = claim(p)
    assert latest.job_id == second.job_id == first.job_id
    assert len({first.execution_token, second.execution_token, latest.execution_token}) == 3
    for table in ("quiz_slots", "quiz_items", "quiz_item_claims"):
        assert database_state(p.engine)[table] == before[table]
    for old in (first, second):
        for operation in (renew_generation, release_generation):
            with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
                perform(p, old, operation)
        with Session(p.engine) as session, session.begin():
            with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
                store_generated_item(
                    session,
                    p.job_id,
                    1,
                    p.output,
                    execution_token=old.execution_token,
                    recovery_epoch=old.recovery_epoch,
                )
    with Session(p.engine) as session, session.begin():
        assert (
            store_generated_item(
                session,
                p.job_id,
                1,
                p.output,
                execution_token=latest.execution_token,
                recovery_epoch=latest.recovery_epoch,
            ).item.id
            == item_id
        )


@pytest.mark.parametrize("rollback", [False, True])
def test_two_claimants_wait_and_observe_commit_or_rollback(ready, rollback):
    p = ready
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = claim_generation(session, p.job_id)
            future = pool.submit(claim, p)
            wait_for_control(p.engine, future)
            if rollback:
                session.rollback()
        second = future.result(timeout=10)
    if rollback:
        assert second.execution_token != first.execution_token
    else:
        assert second is None


def test_waiting_old_owner_cannot_renew_after_expired_job_is_reclaimed(ready):
    p = ready
    first = claim(p)
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            session.execute(select(LearningControl).with_for_update()).all()
            session.execute(
                update(QuizGenerationJob).values(
                    lease_expires_at=p.now - timedelta(seconds=1),
                )
            )
            future = pool.submit(perform, p, first, renew_generation)
            wait_for_control(p.engine, future)
            latest = claim_generation(session, p.job_id)
        with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
            future.result(timeout=10)
    assert latest.execution_token != first.execution_token


@pytest.mark.parametrize("operation", [renew_generation, release_generation])
@pytest.mark.parametrize("change", ["expired", "token", "epoch", "restore", "session"])
def test_invalid_ownership_or_recovery_never_changes_job(ready, operation, change):
    p = ready
    ticket = claim(p)
    if change == "restore":
        before_restore = database_state(p.engine)
        prepare_restore(p.engine)
        assert_prepared_preserves_data(before_restore, database_state(p.engine))
    else:
        with p.engine.begin() as connection:
            if change == "session":
                connection.execute(update(DailySession).values(generation_status="RETRY_WAIT"))
            else:
                values = {
                    "expired": dict(lease_expires_at=p.now - timedelta(seconds=1)),
                    "token": dict(execution_token=uuid4()),
                    "epoch": dict(recovery_epoch=uuid4()),
                }[change]
                connection.execute(update(QuizGenerationJob).values(**values))
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError, match="EXECUTION_REPLACED|RECOVERY_REQUIRED|SESSION_STATE_CONFLICT"
    ):
        perform(p, ticket, operation)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("change", ["epoch", "date", "closed", "session", "plan", "missing"])
def test_claim_rejects_inconsistent_context_without_creating_or_rewriting_work(
    ready, monkeypatch, change
):
    p = ready
    with Session(p.engine) as session, session.begin():
        if change == "epoch":
            session.execute(update(QuizGenerationJob).values(recovery_epoch=uuid4()))
        elif change == "closed":
            session.execute(
                update(DailySession).values(
                    status="ABANDONED",
                    closed_at=p.now,
                    closed_reason="TEST_CLOSED",
                )
            )
        elif change == "session":
            session.execute(update(DailySession).values(generation_status="RUNNING"))
        elif change == "plan":
            job = session.get(QuizGenerationJob, p.job_id)
            value = deepcopy(job.input_snapshot)
            value["execution_backend"] = "UNSUPPORTED"
            job.input_snapshot = value
    if change == "date":
        monkeypatch.setattr(quiz_item_storage, "_now", lambda _: p.now + timedelta(days=1))
    elif change == "missing":
        p.job_id = uuid4()
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError,
        match="EXECUTION_REPLACED|DATE_CHANGED|SESSION_CLOSED|SESSION_STATE_CONFLICT|GENERATION_PLAN_INVALID|JOB_NOT_FOUND",
    ):
        claim(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("pending_flag", [False, True])
@pytest.mark.parametrize("operation", [claim_generation, ensure_generation_slots])
def test_unpublished_source_blocks_execution_even_without_pending_flag(
    ready, pending_flag, operation
):
    p = ready
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningControl).values(
                source_version=1,
                projection_rebuild_required=pending_flag,
            )
        )
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        with pytest.raises(QuizStorageError, match="LEARNING_STATE_PENDING"):
            operation(session, p.job_id)
    assert database_state(p.engine) == before


def test_lease_is_capped_at_midnight_and_cannot_extend_into_next_day(ready, monkeypatch):
    p = ready
    # 저장된 서울 날짜의 deadline을 그대로 사용합니다.
    with Session(p.engine) as session:
        midnight = session.get(DailySession, p.daily_id).deadline_at
    p.now = midnight - timedelta(seconds=15)
    monkeypatch.setattr(quiz_item_storage, "_now", lambda _: p.now)
    ticket = claim(p)
    assert database_state(p.engine)["quiz_generation_jobs"][0]["lease_expires_at"] == midnight
    p.now += timedelta(seconds=1)
    assert perform(p, ticket, renew_generation) == midnight
    p.now = midnight
    before = database_state(p.engine)
    for operation in (renew_generation, release_generation):
        with pytest.raises(QuizStorageError, match="DATE_CHANGED"):
            perform(p, ticket, operation)
    with pytest.raises(QuizStorageError, match="DATE_CHANGED"):
        claim(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    ("operation", "phase"),
    [
        (operation, phase)
        for operation in ("claim", "renew", "release")
        for phase in ("job", "daily", "commit", "date", "lease")
        if (operation, phase) != ("renew", "daily")
    ],
)
def test_dml_commit_date_and_lease_failures_roll_back_both_states(
    ready, monkeypatch, operation, phase
):
    p = ready
    ticket = None if operation == "claim" else claim(p)
    before = database_state(p.engine)
    reached = []

    def fail(connection, cursor, statement, parameters, context, executemany):
        table = "quiz_generation_jobs" if phase == "job" else "daily_sessions"
        if phase in {"job", "daily"} and statement.startswith(f"UPDATE {table}"):
            reached.append(True)
            raise RuntimeError("injected generation failure")

    def after(connection, cursor, statement, parameters, context, executemany):
        if phase in {"date", "lease"} and statement.startswith("UPDATE quiz_generation_jobs"):
            reached.append(True)

    def fail_commit(connection):
        reached.append(True)
        raise RuntimeError("injected generation failure")

    if phase == "date":
        monkeypatch.setattr(
            quiz_item_storage, "_now", lambda _: p.now + timedelta(days=1) if reached else p.now
        )
    if phase == "lease":
        monkeypatch.setattr(
            quiz_generation_execution,
            "_now",
            lambda _: p.now + timedelta(minutes=2) if reached else p.now,
        )
    event.listen(p.engine, "before_cursor_execute", fail)
    event.listen(p.engine, "after_cursor_execute", after)
    if phase == "commit":
        event.listen(p.engine, "commit", fail_commit)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            if operation == "claim":
                claim(p)
            else:
                perform(p, ticket, renew_generation if operation == "renew" else release_generation)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        event.remove(p.engine, "after_cursor_execute", after)
        if phase == "commit":
            event.remove(p.engine, "commit", fail_commit)
    assert database_state(p.engine) == before
