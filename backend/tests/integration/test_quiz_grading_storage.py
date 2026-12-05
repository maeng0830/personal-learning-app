import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic, sleep
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, event, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data
from test_quiz_item_storage import prepared as prepared
from test_quiz_response_input import submission
from test_quiz_response_storage import public_item as public_item

from personal_learning_app import quiz_grading_storage as storage
from personal_learning_app.learning_models import (
    Base,
    GradingJob,
    LearningControl,
    QuizGenerationJob,
    QuizItem,
    QuizResponse,
)
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_grading_storage import get_grading_job, store_subjective_response
from personal_learning_app.quiz_response_storage import store_response
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def case(public_item, monkeypatch):
    p = public_item
    monkeypatch.setattr(storage, "_now", lambda _: p.now)
    p.submission = submission(answer={"format": "SUBJECTIVE", "text": " \n가짜 학습자 답변\t "})
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == p.job_id)
            .values(status="SUCCEEDED", execution_token=None, lease_expires_at=None)
        )
    return p


def accept(p, value=None, **overrides):
    with Session(p.engine) as session, session.begin():
        result = store_subjective_response(
            session,
            p.item_id,
            value or p.submission,
            **(dict(execution_backend="SCRIPTED", prompt_version="grading-v1") | overrides),
        )
        return result.response.id, result.job.id


@pytest.mark.parametrize("prepared", [True], indirect=True)
class TestSubjectiveGradingStorage:
    def test_original_request_and_response_are_saved_atomically(self, case):
        p = case
        response_id, job_id = accept(p)
        with Session(p.engine) as session:
            response = session.get(QuizResponse, response_id)
            job = get_grading_job(session, response_id)
            plan = GradingPlan.model_validate_json(json.dumps(job.input_snapshot))
            assert job.id == job_id and job.status == "QUEUED"
            assert job.next_run_at == p.now and job.recovery_epoch is None
            assert job.execution_token is job.lease_expires_at is None
            assert plan.request.item_id == p.item_id and plan.request.response_id == response_id
            assert plan.request.question.model_dump(mode="json") == p.output
            assert plan.request.unit == p.plan.slots[0].unit
            assert {c.claim.claim_id: c for c in plan.request.claims} == {
                c.claim.claim_id: c for c in p.plan.slots[0].claims
            }
            assert len(plan.request.claims) == 2
            assert [c.claim.claim_id for c in plan.request.claims] == [
                c["claim_id"] for c in response.input_snapshot["claims"]
            ]
            assert plan.request.answer == response.answer["text"] == "가짜 학습자 답변"
            assert session.get(LearningControl, 1).next_receipt_seq == 2

    @pytest.mark.parametrize(
        "status",
        [
            "QUEUED",
            "RUNNING",
            "RETRY_WAIT",
            "SUCCEEDED",
            "FAILED",
            "CANCELLED",
            "BLOCKED_BY_RECOVERY",
        ],
    )
    def test_same_submission_never_replaces_job_or_original_inputs(self, case, monkeypatch, status):
        p = case
        original = accept(p)
        with p.engine.begin() as connection:
            changes = dict(status=status, next_run_at=p.now + timedelta(minutes=10))
            if status == "RUNNING":
                changes.update(
                    execution_token=uuid4(), lease_expires_at=p.now + timedelta(minutes=2)
                )
            elif status == "BLOCKED_BY_RECOVERY":
                epoch = uuid4()
                changes.update(recovery_epoch=epoch, recovery_previous_status="RUNNING")
                connection.execute(
                    update(LearningControl).values(
                        recovery_epoch=epoch,
                        recovery_required=True,
                        projection_rebuild_required=True,
                    )
                )
            connection.execute(update(GradingJob).values(**changes))
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(days=1))
        before = database_state(p.engine)
        assert accept(p, execution_backend=None, prompt_version=None) == original
        assert database_state(p.engine) == before

    @pytest.mark.parametrize(
        "settings",
        [
            {"execution_backend": "OPENAI"},
            {"execution_backend": None},
            {"prompt_version": "invalid version"},
            {"prompt_version": None},
        ],
    )
    def test_invalid_settings_roll_back_answer_and_receipt(self, case, settings):
        before = database_state(case.engine)
        with pytest.raises(QuizStorageError, match="GRADING_PLAN_INVALID"):
            accept(case, **settings)
        assert database_state(case.engine) == before

    @pytest.mark.parametrize(
        "answer,code",
        [
            ({"format": "MCQ", "choice_id": "A"}, "SUBJECTIVE_REQUIRED"),
            ({"format": "SUBJECTIVE", "text": " "}, "INVALID_ANSWER"),
        ],
    )
    def test_rejects_wrong_or_empty_answer_without_partial_registration(self, case, answer, code):
        before = database_state(case.engine)
        with pytest.raises(QuizStorageError, match=code):
            accept(case, case.submission | {"answer": answer})
        assert database_state(case.engine) == before

    def test_does_not_repair_an_existing_response_without_a_job(self, case):
        p = case
        with Session(p.engine) as session, session.begin():
            store_response(session, p.item_id, p.submission)
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="GRADING_JOB_MISSING"):
            accept(p)
        assert database_state(p.engine) == before

    @pytest.mark.parametrize("phase", ["insert", "commit", "date"])
    def test_failure_rolls_back_answer_counter_and_job(self, case, monkeypatch, phase):
        p = case
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO grading_jobs"):
                if phase == "insert":
                    raise RuntimeError("injected")
                if phase == "date":
                    monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(days=1))

        def fail_commit(connection):
            raise RuntimeError("injected")

        event.listen(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.listen(p.engine, "commit", fail_commit)
        try:
            with pytest.raises((RuntimeError, QuizStorageError)):
                accept(p)
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
            if phase == "commit":
                event.remove(p.engine, "commit", fail_commit)
        assert database_state(p.engine) == before
        monkeypatch.setattr(storage, "_now", lambda _: p.now)
        assert accept(p)[0] is not None

    @pytest.mark.parametrize("same_key", [True, False])
    def test_concurrent_submissions_converge_or_conflict(self, case, same_key):
        p, barrier = case, Barrier(2)

        def work(number):
            barrier.wait(timeout=10)
            value = (
                p.submission
                if same_key or number == 0
                else p.submission | {"submission_key": uuid4()}
            )
            try:
                return accept(p, value)
            except QuizStorageError as error:
                return error.code

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(work, range(2)))
        if same_key:
            assert results[0] == results[1]
        else:
            assert results.count("ALREADY_ANSWERED") == 1
        with Session(p.engine) as session:
            assert session.scalar(select(func.count()).select_from(GradingJob)) == 1
            assert session.scalar(select(func.count()).select_from(QuizResponse)) == 1
            assert session.get(LearningControl, 1).next_receipt_seq == 2

    def test_read_has_no_creation_or_autoflush_and_protects_dirty_jobs(self, case):
        p = case
        with Session(p.engine) as session:
            session.add(GradingJob())
            assert get_grading_job(session, uuid4()) is None
            assert len(session.new) == 1
        response_id, _ = accept(p)
        with Session(p.engine) as session, session.begin():
            job = get_grading_job(session, response_id)
            job.status = "RETRY_WAIT"
            with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
                get_grading_job(session, response_id)
            with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
                store_subjective_response(
                    session,
                    p.item_id,
                    p.submission,
                    execution_backend="SCRIPTED",
                    prompt_version="grading-v1",
                )
            assert job.status == "RETRY_WAIT" and session.is_modified(job)
            session.rollback()

    @pytest.mark.parametrize(
        "status",
        [
            "QUEUED",
            "RUNNING",
            "RETRY_WAIT",
            "SUCCEEDED",
            "FAILED",
            "CANCELLED",
            "BLOCKED_BY_RECOVERY",
        ],
    )
    def test_restore_preserves_inputs_and_backoff_and_never_requeues_terminal_jobs(
        self, case, status
    ):
        p = case
        response_id, job_id = accept(p)
        with p.engine.begin() as connection:
            changes = dict(status=status, next_run_at=p.now + timedelta(minutes=10))
            if status == "RUNNING":
                changes.update(
                    execution_token=uuid4(), lease_expires_at=p.now + timedelta(minutes=2)
                )
            elif status == "BLOCKED_BY_RECOVERY":
                changes.update(recovery_epoch=uuid4(), recovery_previous_status="RUNNING")
            connection.execute(update(GradingJob).values(**changes))
        before = database_state(p.engine)
        expected_count = int(status in {"QUEUED", "RUNNING", "RETRY_WAIT"})
        assert prepare_restore(p.engine)["blocked_grading_jobs"] == expected_count
        after = database_state(p.engine)
        assert after["responses"] == before["responses"]
        expected = before["grading_jobs"][0]
        if status in {"QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY"}:
            expected = expected | dict(
                status="BLOCKED_BY_RECOVERY",
                execution_token=None,
                lease_expires_at=None,
                recovery_epoch=after["learning_control"][0]["recovery_epoch"],
                recovery_previous_status="RUNNING" if status == "BLOCKED_BY_RECOVERY" else status,
            )
        assert after["grading_jobs"] == [expected]
        assert prepare_restore(p.engine)["blocked_grading_jobs"] == 0
        assert database_state(p.engine) == after
        assert accept(p, prompt_version=None) == (response_id, job_id)
        assert database_state(p.engine) == after

    def test_restore_blocks_new_answers(self, case):
        p = case
        prepare_restore(p.engine)
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
            accept(p)
        assert database_state(p.engine) == before

    @pytest.mark.parametrize("phase", ["grading", "commit"])
    def test_failed_restore_rolls_back_all_changes(self, case, phase):
        p = case
        accept(p)
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if phase == "grading" and statement.startswith("UPDATE grading_jobs"):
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

    def test_restore_waiting_for_registration_blocks_the_same_job(self, case):
        p = case
        with ThreadPoolExecutor(1) as pool:
            with Session(p.engine) as first, first.begin():
                result = store_subjective_response(
                    first,
                    p.item_id,
                    p.submission,
                    execution_backend="SCRIPTED",
                    prompt_version="grading-v1",
                )
                job_id = result.job.id
                response_id = result.response.id
                future = pool.submit(prepare_restore, p.engine)
                deadline, waiting = monotonic() + 5, False
                while monotonic() < deadline:
                    with p.engine.connect() as connection:
                        waiting = connection.scalar(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                                "AND wait_event_type='Lock' AND query LIKE '%learning_control%')"
                            )
                        )
                    if waiting:
                        break
                    assert not future.done()
                    sleep(0.02)
                assert waiting
            assert future.result(timeout=10)["blocked_grading_jobs"] == 1
        with Session(p.engine) as session:
            job = session.get(GradingJob, job_id)
            assert job.status == "BLOCKED_BY_RECOVERY" and job.response_id == response_id
            assert session.get(LearningControl, 1).next_receipt_seq == 2

    @pytest.mark.parametrize(
        "change",
        [
            {"status": "BLOCKED_BY_BUDGET"},
            {"status": "RUNNING"},
            {"execution_token": uuid4()},
            {"status": "BLOCKED_BY_RECOVERY"},
            {"recovery_previous_status": "QUEUED"},
            {"input_snapshot": {}},
            {"input_snapshot": {"schema_version": None}},
            {"response_id": uuid4()},
        ],
    )
    def test_database_constraints(self, case, change):
        p = case
        accept(p)
        before = database_state(p.engine)
        with pytest.raises(IntegrityError), p.engine.begin() as connection:
            connection.execute(update(GradingJob).values(**change))
        assert database_state(p.engine) == before

    def test_database_prevents_duplicate_jobs(self, case):
        p = case
        accept(p)
        before = database_state(p.engine)
        duplicate = before["grading_jobs"][0] | {"id": uuid4()}
        with pytest.raises(IntegrityError) as error, p.engine.begin() as connection:
            connection.execute(insert(GradingJob).values(**duplicate))
        assert error.value.orig.sqlstate == "23505"
        assert database_state(p.engine) == before

    def test_answer_history_cannot_be_cascade_deleted(self, case):
        p = case
        response_id, _ = accept(p)
        before = database_state(p.engine)
        with pytest.raises(IntegrityError) as error, p.engine.begin() as connection:
            connection.execute(delete(QuizResponse).where(QuizResponse.id == response_id))
        assert error.value.orig.sqlstate == "23503"
        assert database_state(p.engine) == before


def test_migration_preserves_existing_response_history(database_engine, migration_command):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(database_engine, include_grading=False)
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0009_quiz_responses"],
        check=True,
        capture_output=True,
    )
    existing = database_state(database_engine, reflect=True)
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        assert connection.scalar(select(LearningControl.next_receipt_seq)) == 2
        assert connection.scalar(select(func.count()).select_from(GradingJob)) == 0
    before = database_state(database_engine)
    existing["learning_control"][0].update(source_version=0, published_source_version=0)
    assert before == existing | {
        "grading_jobs": [],
        "grading_outcomes": [],
        "learning_events": [],
        "learning_replay_jobs": [],
        "learning_unit_states": [],
        "recipe_states": [],
    }
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0009_quiz_responses"],
        check=True,
        capture_output=True,
    )
    subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(database_engine) == before


def test_failed_migration_preserves_schema_and_revision(database_engine, migration_command):
    subprocess.run(
        migration_command[:-1] + ["0009_quiz_responses"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE grading_jobs (marker integer)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0009_quiz_responses"
        )
        assert connection.scalar(select(LearningControl.next_receipt_seq)) == 1
