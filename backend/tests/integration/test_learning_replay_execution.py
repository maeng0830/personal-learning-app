import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data
from test_knowledge_storage import apply, document_for
from test_learning_event_storage import wait_for_control
from test_learning_replay_storage import exclude

from personal_learning_app import learning_replay_input, learning_replay_storage
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning import LearningObservation
from personal_learning_app.learning_models import (
    LearningControl,
    LearningEvent,
    LearningReplayJob,
    QuizItem,
    QuizResponse,
)
from personal_learning_app.learning_replay_input import load_learning_replay_input
from personal_learning_app.learning_replay_storage import (
    LearningReplayClaim,
    claim_learning_replay,
    release_learning_replay,
    renew_learning_replay,
)
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def ready(migrated_engine):
    seed_restore_data(migrated_engine, include_outcomes=True, include_events=True)
    with migrated_engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob).values(
                status="QUEUED",
                execution_token=None,
                lease_expires_at=None,
                target_source_version=None,
                next_run_at=func.clock_timestamp(),
            )
        )
        now = connection.scalar(select(func.clock_timestamp()))
        job_id = connection.scalar(select(LearningReplayJob.id))
    return SimpleNamespace(
        engine=migrated_engine,
        replay_id=job_id,
        now=now,
        response_id=UUID(int=7005),
        item_id=UUID(int=7004),
    )


def claim(p):
    with Session(p.engine) as session, session.begin():
        return claim_learning_replay(session, p.replay_id)


def perform(p, lease, operation):
    with Session(p.engine) as session, session.begin():
        return operation(session, lease)


def test_claim_freezes_target_and_heads_without_changing_history_or_publication(ready):
    p = ready
    before = database_state(p.engine)
    lease = claim(p)
    after = database_state(p.engine)
    assert isinstance(lease, LearningReplayClaim) and lease.target_source_version == 1
    assert str(lease.execution_token) not in repr(lease)
    assert [(h.vault_id, h.scope_key) for h in lease.knowledge_heads] == sorted(
        (row["vault_id"], row["scope_key"]) for row in before["knowledge_scopes"]
    )
    row = after["learning_replay_jobs"][0]
    assert row["execution_token"] == lease.execution_token and row["status"] == "RUNNING"
    assert row["lease_expires_at"] > p.now
    assert {k: v for k, v in before.items() if k != "learning_replay_jobs"} == {
        k: v for k, v in after.items() if k != "learning_replay_jobs"
    }
    assert claim(p) is None and database_state(p.engine) == after


@pytest.mark.parametrize("rollback", [False, True])
def test_concurrent_claim_waits_and_observes_commit_or_rollback(ready, rollback):
    p = ready
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = claim_learning_replay(session, p.replay_id)
            future = pool.submit(claim, p)
            wait_for_control(p.engine, future)
            if rollback:
                session.rollback()
        second = future.result(timeout=10)
    if rollback:
        assert second is not None and second.execution_token != first.execution_token
    else:
        assert second is None


@pytest.mark.parametrize("status", ["QUEUED", "RETRY_WAIT", "SUCCEEDED", "FAILED", "CANCELLED"])
def test_future_retry_and_final_jobs_are_not_restarted(ready, status):
    p = ready
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob).values(
                status=status,
                target_source_version=1,
                next_run_at=p.now + timedelta(days=1),
            )
        )
    before = database_state(p.engine)
    assert claim(p) is None and database_state(p.engine) == before


def test_renew_release_and_expired_reclaim_preserve_identity_and_retarget_latest_source(ready):
    p = ready
    first = claim(p)
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob).values(lease_expires_at=p.now + timedelta(seconds=10))
        )
    deadline = perform(p, first, renew_learning_replay)
    assert deadline > p.now + timedelta(seconds=50)
    before = database_state(p.engine)
    perform(p, first, release_learning_replay)
    after = database_state(p.engine)
    assert after["learning_replay_jobs"][0] == before["learning_replay_jobs"][0] | dict(
        status="RETRY_WAIT",
        execution_token=None,
        lease_expires_at=None,
    )
    second = claim(p)
    assert second.execution_token != first.execution_token
    exclude(p)
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob).values(lease_expires_at=p.now - timedelta(seconds=1))
        )
    latest = claim(p)
    assert latest.target_source_version == 2 and latest.execution_token != second.execution_token
    assert latest.job_id == first.job_id
    for old in (first, second):
        for operation in (renew_learning_replay, release_learning_replay):
            with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
                perform(p, old, operation)


@pytest.mark.parametrize("operation", [renew_learning_replay, release_learning_replay])
@pytest.mark.parametrize("change", ["expired", "token", "target", "epoch", "restore"])
def test_expired_or_replaced_owners_and_recovery_cannot_modify_job(ready, operation, change):
    p = ready
    lease = claim(p)
    if change == "restore":
        prepare_restore(p.engine)
    else:
        values = {
            "expired": dict(lease_expires_at=p.now - timedelta(seconds=1)),
            "token": dict(execution_token=uuid4()),
            "target": dict(target_source_version=2),
            "epoch": dict(recovery_epoch=uuid4()),
        }[change]
        with p.engine.begin() as connection:
            connection.execute(update(LearningReplayJob).values(**values))
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError, match="EXECUTION_REPLACED|REPLAY_STATE_CONFLICT|RECOVERY_REQUIRED"
    ):
        perform(p, lease, operation)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("operation", ["claim", "renew", "release"])
@pytest.mark.parametrize("phase", ["update", "commit", "deadline"])
def test_operation_failure_rolls_back_job_and_preserves_original_state(
    ready, monkeypatch, operation, phase
):
    p = ready
    lease = None if operation == "claim" else claim(p)
    before = database_state(p.engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        if phase == "update" and statement.startswith("UPDATE learning_replay_jobs"):
            raise RuntimeError("injected replay failure")

    def fail_commit(connection):
        raise RuntimeError("injected replay failure")

    if phase == "deadline":
        moments = iter(
            [p.now] * (2 if operation == "renew" else 1) + [p.now + timedelta(minutes=2)]
        )
        monkeypatch.setattr(learning_replay_storage, "_now", lambda _: next(moments))
    event.listen(p.engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(p.engine, "commit", fail_commit)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            if operation == "claim":
                claim(p)
            else:
                perform(
                    p,
                    lease,
                    renew_learning_replay if operation == "renew" else release_learning_replay,
                )
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(p.engine, "commit", fail_commit)
    assert database_state(p.engine) == before


def test_snapshot_returns_original_immutable_input_without_writes_or_checked_out_connection(ready):
    p = ready
    lease = claim(p)
    before = database_state(p.engine)
    snapshot = load_learning_replay_input(p.engine, lease)
    expected = LearningObservation.model_validate_json(
        json.dumps(before["learning_events"][0]["data"]["observation"])
    )
    assert snapshot.observations == (expected,) and snapshot.claim == lease
    assert p.engine.pool.checkedout() == 0 and database_state(p.engine) == before
    with pytest.raises(FrozenInstanceError):
        snapshot.claim = None


def test_temporary_scope_block_does_not_erase_confirmed_learning_input(ready):
    p = ready
    lease = claim(p)
    with p.engine.begin() as connection:
        connection.execute(
            update(KnowledgeScope)
            .where(KnowledgeScope.scope_key == "knowledge")
            .values(
                enabled=False,
                sync_state="BLOCKED",
            )
        )
    snapshot = load_learning_replay_input(p.engine, lease)
    assert snapshot.observations[0].valid


def test_restore_and_new_full_do_not_resume_job_or_allow_new_claim(ready):
    p = ready
    claim(p)
    prepare_restore(p.engine)
    apply(p.engine, document_for(revision=43))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
        claim(p)
    assert database_state(p.engine) == before


def test_excluded_and_graded_events_are_one_permanently_excluded_input(ready):
    p = ready
    exclude(p)
    lease = claim(p)
    before = database_state(p.engine)
    snapshot = load_learning_replay_input(p.engine, lease)
    assert len(snapshot.observations) == 1
    value = snapshot.observations[0]
    assert not value.valid and value.score == 0 and value.receipt_seq == 1
    assert len(before["learning_events"]) == 2 and database_state(p.engine) == before


def test_ungraded_exclusion_keeps_null_score_and_original_receipt_order(ready):
    p = ready
    exclude(
        SimpleNamespace(
            engine=p.engine,
            now=p.now,
            response_id=UUID(int=6005),
            item_id=UUID(int=6004),
        )
    )
    snapshot = load_learning_replay_input(p.engine, claim(p))
    assert [value.receipt_seq for value in snapshot.observations] == [1, 2]
    graded, ungraded = snapshot.observations
    assert graded.valid and graded.score == 0
    assert not ungraded.valid and ungraded.score is None


@pytest.mark.fresh_database
@pytest.mark.parametrize("field", ["weight", "parameters"])
def test_stored_event_is_strictly_revalidated_even_when_bool_equals_number(ready, field):
    p = ready
    lease = claim(p)
    with p.engine.begin() as connection:
        value = deepcopy(connection.scalar(select(LearningEvent.data)))
        if field == "weight":
            value["observation"]["contribution_weight"] = True
        else:
            value["observation"]["parameters"]["interval_initial"] = True
        connection.execute(text("ALTER TABLE learning_events DISABLE TRIGGER USER"))
        connection.execute(update(LearningEvent).values(data=value))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="LEARNING_INPUT_INVALID"):
        load_learning_replay_input(p.engine, lease)
    assert database_state(p.engine) == before and p.engine.pool.checkedout() == 0


@pytest.mark.parametrize(
    "change",
    ["source", "heads", "lease", "restore", "response", "missing_exclusion", "missing_event"],
)
def test_snapshot_refuses_stale_or_unreproducible_input_without_changes(ready, change):
    p = ready
    lease = claim(p)
    if change == "source":
        exclude(p)
    elif change == "heads":
        apply(p.engine, document_for(revision=43))
    elif change == "restore":
        prepare_restore(p.engine)
    else:
        with p.engine.begin() as connection:
            if change == "lease":
                connection.execute(
                    update(LearningReplayJob).values(lease_expires_at=p.now - timedelta(seconds=1))
                )
            elif change == "response":
                connection.execute(
                    update(QuizResponse)
                    .where(QuizResponse.id == p.response_id)
                    .values(confidence=4)
                )
            elif change == "missing_exclusion":
                connection.execute(
                    update(QuizItem)
                    .where(QuizItem.id == p.item_id)
                    .values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
                )
            else:
                connection.execute(update(LearningControl).values(source_version=2))
                connection.execute(update(LearningReplayJob).values(target_source_version=2))
                lease = replace(lease, target_source_version=2)
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError,
        match="REPLAY_INPUT_CHANGED|EXECUTION_REPLACED|RECOVERY_REQUIRED|LEARNING_INPUT_INVALID|LEARNING_EVENT_MISSING",
    ):
        load_learning_replay_input(p.engine, lease)
    assert p.engine.pool.checkedout() == 0 and database_state(p.engine) == before


@pytest.mark.parametrize("change", ["event", "head"])
def test_read_snapshot_does_not_mix_concurrent_event_or_head_commits(ready, change):
    p = ready
    lease = claim(p)
    changed = []

    def concurrent(connection, cursor, statement, parameters, context, executemany):
        if (
            not changed
            and "FROM learning_control" in statement
            and connection.get_isolation_level() == "REPEATABLE READ"
        ):
            changed.append(True)
            with ThreadPoolExecutor(1) as pool:
                future = (
                    pool.submit(exclude, p)
                    if change == "event"
                    else pool.submit(apply, p.engine, document_for(revision=43))
                )
                future.result(timeout=10)

    event.listen(p.engine, "after_cursor_execute", concurrent)
    try:
        snapshot = load_learning_replay_input(p.engine, lease)
    finally:
        event.remove(p.engine, "after_cursor_execute", concurrent)
    assert changed and len(snapshot.observations) == 1 and snapshot.observations[0].valid
    assert snapshot.claim.target_source_version == 1 and p.engine.pool.checkedout() == 0
    with pytest.raises(QuizStorageError, match="REPLAY_INPUT_CHANGED"):
        load_learning_replay_input(p.engine, lease)


def test_read_snapshot_enforces_database_read_only_mode(ready, monkeypatch):
    p = ready
    lease = claim(p)
    before = database_state(p.engine)

    def write(session, *args, **kwargs):
        session.execute(update(LearningControl).values(next_receipt_seq=999))

    monkeypatch.setattr(learning_replay_input, "_event_values", write)
    with pytest.raises(DBAPIError) as error:
        load_learning_replay_input(p.engine, lease)
    assert error.value.orig.sqlstate == "25006"
    assert database_state(p.engine) == before and p.engine.pool.checkedout() == 0
