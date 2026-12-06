import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data
from test_learning_event_storage import wait_for_control
from test_quiz_outcome_storage import clocked_item as clocked_item
from test_quiz_outcome_storage import mcq
from test_quiz_outcome_storage import prepared as prepared
from test_quiz_outcome_storage import public_item as public_item
from test_quiz_response_input import submission

from personal_learning_app import quiz_outcome_storage
from personal_learning_app.learning_models import (
    Base,
    GradingOutcome,
    LearningControl,
    LearningReplayJob,
    QuizGenerationJob,
    QuizItem,
)
from personal_learning_app.learning_replay_storage import (
    _request_learning_replay,
    get_learning_replay_job,
    prepare_replay_restore,
)
from personal_learning_app.quiz_outcome_storage import (
    _lock_context,
    get_grading_outcome,
    record_invalidated_outcome,
    store_mcq_response,
)
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


def row(p):
    return database_state(p.engine)["learning_replay_jobs"][0]


def exclude(p):
    with Session(p.engine) as session, session.begin():
        _lock_context(session, p.response_id)
        session.execute(
            update(QuizItem)
            .where(QuizItem.id == p.item_id)
            .values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
        )
        return record_invalidated_outcome(session, p.response_id).id


@pytest.fixture
def queued(clocked_item):
    p = clocked_item
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob).values(
                status="SUCCEEDED", execution_token=None, lease_expires_at=None
            )
        )
    p.answer = submission()
    p.outcome_id = mcq(p, p.answer)
    with Session(p.engine) as session:
        p.response_id = session.get(GradingOutcome, p.outcome_id).response_id
        p.replay_id = session.scalar(select(LearningReplayJob.id))
    return p


def running(p):
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob).values(
                status="RUNNING",
                target_source_version=1,
                execution_token=uuid4(),
                lease_expires_at=p.now + timedelta(minutes=5),
                next_run_at=p.now + timedelta(minutes=10),
            )
        )


@pytest.mark.parametrize("prepared", [False], indirect=True)
class TestReplayRegistration:
    def test_no_need_and_read_only_queries_create_nothing(self, clocked_item):
        p = clocked_item
        before = database_state(p.engine)
        with Session(p.engine) as session, session.begin():
            assert _request_learning_replay(session) is None
            assert get_learning_replay_job(session, uuid4()) is None
            session.add(LearningReplayJob())
            assert get_learning_replay_job(session, uuid4()) is None and len(session.new) == 1
            session.rollback()
        assert database_state(p.engine) == before

    @pytest.mark.parametrize("phase", ["insert", "date", "commit"])
    def test_failure_rolls_back_answer_event_version_and_job(
        self, clocked_item, monkeypatch, phase
    ):
        p = clocked_item
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO learning_replay_jobs"):
                if phase == "insert":
                    raise RuntimeError("injected")
                if phase == "date":
                    monkeypatch.setattr(
                        quiz_outcome_storage, "_now", lambda _: p.now + timedelta(days=1)
                    )

        def fail_commit(connection):
            raise RuntimeError("injected")

        event.listen(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.listen(p.engine, "commit", fail_commit)
        try:
            with pytest.raises((RuntimeError, QuizStorageError)):
                mcq(p, submission())
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
            if phase == "commit":
                event.remove(p.engine, "commit", fail_commit)
        assert database_state(p.engine) == before

    def test_concurrent_retransmission_waits_for_commit_and_reuses_job(self, clocked_item):
        p = clocked_item
        value = submission()
        with ThreadPoolExecutor(1) as pool:
            with Session(p.engine) as session, session.begin():
                identifier = store_mcq_response(session, p.item_id, value).id
                replay_id = session.scalar(select(LearningReplayJob.id))
                future = pool.submit(mcq, p, value)
                wait_for_control(p.engine, future, table="knowledge_vaults")
            assert future.result(timeout=10) == identifier
        assert row(p)["id"] == replay_id
        assert len(database_state(p.engine)["learning_events"]) == 1

    @pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY"])
    def test_new_event_reuses_active_job_without_touching_frozen_input_or_backoff(
        self, queued, status
    ):
        p = queued
        if status in {"RUNNING", "BLOCKED_BY_RECOVERY"}:
            running(p)
        elif status == "RETRY_WAIT":
            with p.engine.begin() as connection:
                connection.execute(
                    update(LearningReplayJob).values(
                        status=status,
                        target_source_version=1,
                        next_run_at=p.now + timedelta(minutes=10),
                    )
                )
        if status == "BLOCKED_BY_RECOVERY":
            assert prepare_restore(p.engine)["blocked_replay_jobs"] == 1
        before = row(p)
        exclude(p)
        assert row(p) == before
        with Session(p.engine) as session:
            control = session.get(LearningControl, 1)
            assert control.source_version == 2 and control.published_source_version == 0
            assert control.projection_rebuild_required
            assert control.recovery_required == (status == "BLOCKED_BY_RECOVERY")
        state = database_state(p.engine)
        assert mcq(p, p.answer) == p.outcome_id and database_state(p.engine) == state

    def test_missing_job_is_not_automatically_backfilled(self, queued):
        p = queued
        with p.engine.begin() as connection:
            connection.execute(delete(LearningReplayJob))
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="REPLAY_JOB_MISSING"):
            mcq(p, p.answer)
        assert database_state(p.engine) == before
        with Session(p.engine) as session:
            assert get_grading_outcome(session, p.response_id).id == p.outcome_id

    @pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "CANCELLED"])
    def test_final_job_is_preserved_and_new_cause_creates_a_separate_job(self, queued, status):
        p = queued
        with p.engine.begin() as connection:
            connection.execute(
                update(LearningReplayJob).values(status=status, target_source_version=1)
            )
        before = database_state(p.engine)
        with Session(p.engine) as session, session.begin():
            assert _request_learning_replay(session).id == p.replay_id
        assert mcq(p, p.answer) == p.outcome_id and database_state(p.engine) == before
        exclude(p)
        after = database_state(p.engine)
        assert len(after["learning_replay_jobs"]) == 2
        assert (
            next(j for j in after["learning_replay_jobs"] if j["id"] == p.replay_id)
            == before["learning_replay_jobs"][0]
        )
        new = next(j for j in after["learning_replay_jobs"] if j["id"] != p.replay_id)
        assert new["status"] == "QUEUED" and new["target_source_version"] is None

    @pytest.mark.parametrize("condition", ["epoch", "held_state", "future_target"])
    def test_invalid_active_state_rolls_back_new_event_and_invalidation(self, queued, condition):
        p = queued
        with p.engine.begin() as connection:
            if condition == "epoch":
                values = dict(recovery_epoch=uuid4())
            elif condition == "held_state":
                values = dict(
                    status="BLOCKED_BY_RECOVERY",
                    recovery_epoch=uuid4(),
                    recovery_previous_status="QUEUED",
                )
            else:
                values = dict(
                    status="RUNNING",
                    target_source_version=3,
                    execution_token=uuid4(),
                    lease_expires_at=p.now + timedelta(minutes=5),
                )
            connection.execute(update(LearningReplayJob).values(**values))
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="REPLAY_STATE_CONFLICT"):
            exclude(p)
        assert database_state(p.engine) == before

    def test_held_new_need_is_created_only_as_blocked_job(self, queued):
        p = queued
        with p.engine.begin() as connection:
            connection.execute(delete(LearningReplayJob))
        assert prepare_restore(p.engine)["blocked_replay_jobs"] == 0
        exclude(p)
        job = row(p)
        with Session(p.engine) as session:
            control = session.get(LearningControl, 1)
            assert control.recovery_required and control.source_version == 2
            assert job["recovery_epoch"] == control.recovery_epoch
        assert job["id"] != p.replay_id and job["status"] == "BLOCKED_BY_RECOVERY"
        assert job["recovery_previous_status"] == "QUEUED"
        assert (
            job["target_source_version"]
            is job["execution_token"]
            is job["lease_expires_at"]
            is None
        )

    @pytest.mark.parametrize(
        "status", ["QUEUED", "RUNNING", "RETRY_WAIT", "SUCCEEDED", "FAILED", "CANCELLED"]
    )
    def test_restore_preserves_target_backoff_and_terminal_history(self, queued, status):
        p = queued
        if status == "RUNNING":
            running(p)
        elif status != "QUEUED":
            with p.engine.begin() as connection:
                connection.execute(
                    update(LearningReplayJob).values(
                        status=status,
                        target_source_version=1,
                        next_run_at=p.now + timedelta(minutes=10),
                    )
                )
        before = row(p)
        active = status in {"QUEUED", "RUNNING", "RETRY_WAIT"}
        assert prepare_restore(p.engine)["blocked_replay_jobs"] == int(active)
        after = row(p)
        if active:
            assert (
                after["status"] == "BLOCKED_BY_RECOVERY"
                and after["recovery_previous_status"] == status
            )
            assert after["target_source_version"] == before["target_source_version"]
            assert after["next_run_at"] == before["next_run_at"]
            assert after["execution_token"] is after["lease_expires_at"] is None
        else:
            assert after == before
        state = database_state(p.engine)
        assert prepare_restore(p.engine)["blocked_replay_jobs"] == 0
        assert database_state(p.engine) == state

    def test_restore_waits_for_event_registration_and_blocks_the_same_job(self, clocked_item):
        p = clocked_item
        with p.engine.begin() as connection:
            connection.execute(
                update(QuizGenerationJob).values(
                    status="SUCCEEDED", execution_token=None, lease_expires_at=None
                )
            )
        with ThreadPoolExecutor(1) as pool:
            with Session(p.engine) as session, session.begin():
                store_mcq_response(session, p.item_id, submission())
                replay_id = session.scalar(select(LearningReplayJob.id))
                future = pool.submit(prepare_restore, p.engine)
                wait_for_control(p.engine, future, table="knowledge_scopes")
            assert future.result(timeout=10)["blocked_replay_jobs"] == 1
        assert row(p)["id"] == replay_id and row(p)["status"] == "BLOCKED_BY_RECOVERY"

    @pytest.mark.parametrize("phase", ["replay", "commit"])
    def test_failed_restore_rolls_back_scope_control_and_job(self, queued, phase):
        p = queued
        running(p)
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if phase == "replay" and statement.startswith("UPDATE learning_replay_jobs"):
                raise RuntimeError("injected")

        def fail_commit(connection):
            raise RuntimeError("injected")

        event.listen(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.listen(p.engine, "commit", fail_commit)
        try:
            with pytest.raises(RuntimeError, match="injected"):
                prepare_restore(p.engine)
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
            if phase == "commit":
                event.remove(p.engine, "commit", fail_commit)
        assert database_state(p.engine) == before

    def test_restore_helper_requires_prepared_control_and_reader_preserves_dirty_job(self, queued):
        p = queued
        before = database_state(p.engine)
        with (
            pytest.raises(QuizStorageError, match="RECOVERY_NOT_PREPARED"),
            Session(p.engine) as session,
            session.begin(),
        ):
            prepare_replay_restore(session)
        assert database_state(p.engine) == before
        with Session(p.engine) as session, session.begin():
            job = get_learning_replay_job(session, p.replay_id)
            job.next_run_at = p.now + timedelta(days=1)
            with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
                get_learning_replay_job(session, p.replay_id)
            assert job.next_run_at == p.now + timedelta(days=1)
            session.rollback()

    def test_database_allows_only_one_active_job(self, queued):
        p = queued
        with pytest.raises(IntegrityError) as error, p.engine.begin() as connection:
            connection.execute(LearningReplayJob.__table__.insert().values(id=uuid4()))
        assert error.value.orig.diag.constraint_name == "learning_replay_jobs_active"

    @pytest.mark.parametrize(
        "change",
        [
            {"status": "OTHER"},
            {"status": "RUNNING"},
            {"status": "SUCCEEDED"},
            {"target_source_version": -1},
            {"execution_token": uuid4()},
            {"status": "BLOCKED_BY_RECOVERY"},
        ],
    )
    def test_database_rejects_invalid_states(self, queued, change):
        p = queued
        before = database_state(p.engine)
        with pytest.raises(IntegrityError), p.engine.begin() as connection:
            connection.execute(update(LearningReplayJob).values(**change))
        assert database_state(p.engine) == before


def test_migration_preserves_events_and_does_not_seed_jobs(database_engine, migration_command):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(database_engine, include_outcomes=True, include_events=True)
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0012_learning_events"],
        check=True,
        capture_output=True,
    )
    before = database_state(database_engine, reflect=True)
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(database_engine) == before | {
        name: [] for name in Base.metadata.tables.keys() - before.keys()
    }
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_failed_migration_preserves_previous_schema_and_revision(
    database_engine, migration_command
):
    subprocess.run(
        migration_command[:-1] + ["0012_learning_events"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE learning_replay_jobs (marker integer)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0012_learning_events"
        )
