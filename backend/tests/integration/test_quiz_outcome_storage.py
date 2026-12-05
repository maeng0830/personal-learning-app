import copy
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from learning_llm_helpers import grading_response
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data
from test_quiz_grading_storage import accept as register_subjective
from test_quiz_grading_storage import case as case
from test_quiz_item_storage import prepared as prepared
from test_quiz_response_input import submission
from test_quiz_response_storage import public_item as public_item

from personal_learning_app import quiz_item_storage
from personal_learning_app import quiz_outcome_storage as storage
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning_llm import validate_grading_output
from personal_learning_app.learning_models import (
    Base,
    GradingJob,
    GradingOutcome,
    LearningControl,
    QuizItem,
    QuizResponse,
)
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_outcome_storage import (
    get_grading_outcome,
    record_invalidated_outcome,
    store_mcq_response,
    store_subjective_outcome,
    store_ungraded_outcome,
)
from personal_learning_app.quiz_response_storage import store_response
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def clocked_item(public_item, monkeypatch):
    monkeypatch.setattr(storage, "_now", lambda _: public_item.now)
    return public_item


@pytest.fixture
def running(case, monkeypatch):
    p = case
    p.response_id, p.grading_id = register_subjective(p)
    p.execution_token = uuid4()
    monkeypatch.setattr(storage, "_now", lambda _: p.now)
    with p.engine.begin() as connection:
        connection.execute(
            update(GradingJob).values(
                status="RUNNING",
                execution_token=p.execution_token,
                lease_expires_at=p.now + timedelta(minutes=5),
            )
        )
    with Session(p.engine) as session:
        p.request = GradingPlan.model_validate_json(
            json.dumps(session.get(GradingJob, p.grading_id).input_snapshot)
        ).request
    p.result = validate_grading_output(p.request, grading_response())
    return p


def mcq(p, value):
    with Session(p.engine) as session, session.begin():
        result = store_mcq_response(session, p.item_id, value)
        return result.id


def grade(p, value=None, **overrides):
    with Session(p.engine) as session, session.begin():
        return store_subjective_outcome(
            session,
            p.response_id,
            p.result if value is None else value,
            **(dict(execution_token=p.execution_token, recovery_epoch=None) | overrides),
        ).id


def ungraded(p, reason):
    with Session(p.engine) as session, session.begin():
        return store_ungraded_outcome(
            session, p.response_id, reason, execution_token=p.execution_token, recovery_epoch=None
        ).id


def invalidate(p):
    with Session(p.engine) as session, session.begin():
        return record_invalidated_outcome(session, p.response_id).id


@pytest.mark.parametrize("prepared", [False], indirect=True)
class TestMcqOutcomes:
    def test_concurrent_submission_creates_one_answer_and_result(self, clocked_item):
        p = clocked_item
        value = submission()
        barrier = Barrier(2)

        def work(_):
            barrier.wait(timeout=10)
            return mcq(p, value)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(work, range(2)))
        assert results[0] == results[1]
        with Session(p.engine) as session:
            assert session.scalar(select(func.count()).select_from(QuizResponse)) == 1
            assert session.scalar(select(func.count()).select_from(GradingOutcome)) == 1
            assert session.get(LearningControl, 1).next_receipt_seq == 2

    @pytest.mark.parametrize("choice,score", [("A", 1), ("B", 0)])
    def test_answer_and_result_are_atomic_and_idempotent(self, clocked_item, choice, score):
        p = clocked_item
        value = submission(answer={"format": "MCQ", "choice_id": choice})
        identifier = mcq(p, value)
        before = database_state(p.engine)
        assert mcq(p, value) == identifier
        assert database_state(p.engine) == before
        with Session(p.engine) as session:
            result = session.get(GradingOutcome, identifier)
            assert result.status == "GRADED" and result.score == score and result.max_score == 1
            assert result.feedback == p.output["explanation"] and result.reason is None
            assert result.grading_version == "mcq-v1"
            assert result.data["result"]["correct_choice_id"] == "A"
            assert session.get(LearningControl, 1).next_receipt_seq == 2
            assert session.scalar(select(func.count()).select_from(GradingJob)) == 0

    def test_existing_answer_without_result_is_not_regraded(self, clocked_item):
        p = clocked_item
        value = submission()
        with Session(p.engine) as session, session.begin():
            store_response(session, p.item_id, value)
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="GRADING_RESULT_MISSING"):
            mcq(p, value)
        assert database_state(p.engine) == before

    @pytest.mark.parametrize("phase", ["insert", "commit", "date"])
    def test_failures_roll_back_answer_result_and_receipt(self, clocked_item, monkeypatch, phase):
        p = clocked_item
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO grading_outcomes"):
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
                mcq(p, submission())
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
            if phase == "commit":
                event.remove(p.engine, "commit", fail_commit)
        assert database_state(p.engine) == before

    def test_invalidation_preserves_confirmed_result_and_prevents_cascade_delete(
        self, clocked_item
    ):
        p = clocked_item
        identifier = mcq(p, submission())
        with Session(p.engine) as session:
            p.response_id = session.get(GradingOutcome, identifier).response_id
        with p.engine.begin() as connection:
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        before = database_state(p.engine)
        assert invalidate(p) == identifier
        after = database_state(p.engine)
        assert after["grading_outcomes"] == before["grading_outcomes"]
        assert after["responses"] == before["responses"]
        assert [
            e["event_type"]
            for e in sorted(after["learning_events"], key=lambda e: e["source_version"])
        ] == ["GRADED", "EXCLUDED"]
        with pytest.raises(IntegrityError) as error, p.engine.begin() as connection:
            connection.execute(delete(QuizResponse).where(QuizResponse.id == p.response_id))
        assert error.value.orig.sqlstate == "23503"


@pytest.mark.parametrize("prepared", [True], indirect=True)
class TestSubjectiveOutcomes:
    @pytest.mark.parametrize("condition", ["next_day", "disabled_scope", "projection_pending"])
    def test_accepted_answer_can_complete_without_new_generation_eligibility(
        self, running, monkeypatch, condition
    ):
        p = running
        with p.engine.begin() as connection:
            if condition == "next_day":
                later = p.now + timedelta(days=1)
                monkeypatch.setattr(storage, "_now", lambda _: later)
                monkeypatch.setattr(quiz_item_storage, "_now", lambda _: later)
                connection.execute(
                    update(GradingJob).values(lease_expires_at=later + timedelta(minutes=5))
                )
            elif condition == "disabled_scope":
                connection.execute(update(KnowledgeScope).values(enabled=False))
            else:
                connection.execute(update(LearningControl).values(projection_rebuild_required=True))
        identifier = grade(p)
        with Session(p.engine) as session:
            assert session.get(GradingOutcome, identifier).status == "GRADED"
            assert session.get(QuizResponse, p.response_id).accepted_at == p.now

    @pytest.mark.parametrize("uncertain", [False, True])
    def test_result_snapshot_and_job_completion_are_atomic(self, running, uncertain):
        p = running
        value = validate_grading_output(p.request, grading_response(uncertain=uncertain))
        identifier = grade(p, value)
        before = database_state(p.engine)
        assert grade(p, value) == identifier and database_state(p.engine) == before
        with Session(p.engine) as session:
            result = get_grading_outcome(session, p.response_id)
            job = session.get(GradingJob, p.grading_id)
            assert result.score == (None if uncertain else 2) and result.max_score == 3
            assert result.status == ("UNCERTAIN" if uncertain else "GRADED")
            assert result.data["result"] == value.model_dump(mode="json")
            assert result.data["request_id"] == str(p.request.request_id)
            assert job.status == "SUCCEEDED" and job.execution_token is job.lease_expires_at is None
            assert session.get(QuizResponse, p.response_id).input_snapshot["item"] == p.output

    @pytest.mark.parametrize(
        "reason,status,job_status",
        [
            ("ATTEMPTS_EXHAUSTED", "FAILED", "FAILED"),
            ("INVALID_OUTPUT", "FAILED", "FAILED"),
            ("NOT_CONFIGURED", "FAILED", "FAILED"),
            ("BUDGET_UNAVAILABLE", "SKIPPED_BUDGET", "CANCELLED"),
        ],
    )
    def test_final_ungraded_results_keep_null_scores(self, running, reason, status, job_status):
        p = running
        identifier = ungraded(p, reason)
        before = database_state(p.engine)
        assert ungraded(p, reason) == identifier and database_state(p.engine) == before
        with Session(p.engine) as session:
            result = get_grading_outcome(session, p.response_id)
            assert result.status == status and result.score is None and result.reason == reason
            assert session.get(GradingJob, p.grading_id).status == job_status
        with pytest.raises(QuizStorageError, match="GRADING_RESULT_CONFLICT"):
            grade(p)
        assert database_state(p.engine) == before

    @pytest.mark.parametrize(
        "condition,code",
        [
            ("token", "EXECUTION_REPLACED"),
            ("lease", "EXECUTION_REPLACED"),
            ("epoch", "EXECUTION_REPLACED"),
            ("recovery", "RECOVERY_REQUIRED"),
            ("invalidated", "ITEM_INVALIDATED"),
            ("queued", "EXECUTION_REPLACED"),
            ("snapshot", "GRADING_PLAN_INVALID"),
        ],
    )
    def test_stale_or_invalid_execution_never_creates_results(self, running, condition, code):
        p = running
        overrides = {}
        with p.engine.begin() as connection:
            if condition == "lease":
                connection.execute(update(GradingJob).values(lease_expires_at=p.now))
            elif condition == "recovery":
                connection.execute(
                    update(LearningControl).values(
                        recovery_required=True,
                        projection_rebuild_required=True,
                        recovery_epoch=uuid4(),
                    )
                )
            elif condition == "invalidated":
                connection.execute(
                    update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
                )
            elif condition == "queued":
                connection.execute(
                    update(GradingJob).values(
                        status="QUEUED", execution_token=None, lease_expires_at=None
                    )
                )
            elif condition == "snapshot":
                data = copy.deepcopy(p.request.model_dump(mode="json"))
                data["answer"] = "상충하는 답변"
                connection.execute(
                    update(GradingJob).values(
                        input_snapshot={
                            "schema_version": 1,
                            "execution_backend": "SCRIPTED",
                            "request": data,
                        }
                    )
                )
        if condition == "token":
            overrides["execution_token"] = uuid4()
        if condition == "epoch":
            overrides["recovery_epoch"] = uuid4()
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match=code):
            grade(p, **overrides)
        assert database_state(p.engine) == before

    def test_invalid_rubric_result_preserves_answer_and_running_job(self, running):
        p = running
        before = database_state(p.engine)
        value = p.result.model_copy(
            update={"output": p.result.output.model_copy(update={"score": 3})}
        )
        with pytest.raises(QuizStorageError, match="INVALID_GRADING_RESULT"):
            grade(p, value)
        assert database_state(p.engine) == before

    @pytest.mark.parametrize("phase", ["outcome", "job", "commit", "lease_after_job"])
    def test_write_and_commit_failures_roll_back_result_and_job(self, running, monkeypatch, phase):
        p = running
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if phase == "outcome" and statement.startswith("INSERT INTO grading_outcomes"):
                raise RuntimeError("injected")
            if statement.startswith("UPDATE grading_jobs"):
                if phase == "job":
                    raise RuntimeError("injected")
                if phase == "lease_after_job":
                    monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(minutes=5))

        def fail_commit(connection):
            raise RuntimeError("injected")

        event.listen(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.listen(p.engine, "commit", fail_commit)
        try:
            with pytest.raises((RuntimeError, QuizStorageError)):
                grade(p)
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
            if phase == "commit":
                event.remove(p.engine, "commit", fail_commit)
        assert database_state(p.engine) == before

    def test_concurrent_results_converge(self, running):
        p = running
        barrier = Barrier(2)

        def work(_):
            barrier.wait(timeout=10)
            return grade(p)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(work, range(2)))
        assert results[0] == results[1]
        with Session(p.engine) as session:
            assert session.scalar(select(func.count()).select_from(GradingOutcome)) == 1

    def test_confirmed_result_is_preserved_after_restore_and_invalidation(self, running):
        p = running
        identifier = grade(p)
        with p.engine.begin() as connection:
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        prepare_restore(p.engine)
        before = database_state(p.engine)
        assert invalidate(p) == identifier
        after = database_state(p.engine)
        assert after["grading_outcomes"] == before["grading_outcomes"]
        assert grade(p) == identifier and database_state(p.engine) == after
        with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
            grade(p, execution_token=uuid4())
        assert database_state(p.engine) == after

    @pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_RECOVERY"])
    def test_pending_invalidation_keeps_null_score_and_cancels_job(self, running, status):
        p = running
        with p.engine.begin() as connection:
            values = dict(status=status)
            if status != "RUNNING":
                values.update(execution_token=None, lease_expires_at=None)
            if status == "BLOCKED_BY_RECOVERY":
                values.update(recovery_epoch=uuid4(), recovery_previous_status="RUNNING")
            connection.execute(update(GradingJob).values(**values))
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        identifier = invalidate(p)
        before = database_state(p.engine)
        assert invalidate(p) == identifier and database_state(p.engine) == before
        with Session(p.engine) as session:
            result = get_grading_outcome(session, p.response_id)
            job = session.get(GradingJob, p.grading_id)
            assert result.status == "INVALIDATED" and result.score is None
            assert (
                job.status == "CANCELLED"
                and job.execution_token
                is job.lease_expires_at
                is job.recovery_previous_status
                is None
            )
        with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
            grade(p)

    def test_reads_do_not_flush_and_dirty_outcomes_are_preserved(self, running):
        p = running
        with Session(p.engine) as session:
            session.add(GradingOutcome())
            assert get_grading_outcome(session, p.response_id) is None and len(session.new) == 1
        grade(p)
        with Session(p.engine) as session, session.begin():
            outcome = get_grading_outcome(session, p.response_id)
            outcome.feedback = "저장 전 변경"
            with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
                get_grading_outcome(session, p.response_id)
            assert outcome.feedback == "저장 전 변경" and session.is_modified(outcome)
            session.rollback()

    @pytest.mark.parametrize(
        "change",
        [
            {"score": None},
            {"score": 4},
            {"status": "UNCERTAIN"},
            {"max_score": 2},
            {"grading_version": "other"},
            {"feedback": ""},
            {"data": {"schema_version": None}},
        ],
    )
    def test_database_constraints(self, running, change):
        p = running
        grade(p)
        before = database_state(p.engine)
        with pytest.raises(IntegrityError), p.engine.begin() as connection:
            connection.execute(update(GradingOutcome).values(**change))
        assert database_state(p.engine) == before


def test_migration_preserves_existing_history_without_grading_it(
    database_engine, migration_command
):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(database_engine)
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0010_grading_jobs"], check=True, capture_output=True
    )
    existing = database_state(database_engine, reflect=True)
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    existing["learning_control"][0].update(source_version=0, published_source_version=0)
    assert database_state(database_engine) == existing | {
        "grading_outcomes": [],
        "learning_events": [],
        "learning_replay_jobs": [],
        "learning_unit_states": [],
        "recipe_states": [],
    }
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_failed_migration_preserves_revision(database_engine, migration_command):
    subprocess.run(migration_command[:-1] + ["0010_grading_jobs"], check=True, capture_output=True)
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE grading_outcomes (marker integer)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0010_grading_jobs"
        )
