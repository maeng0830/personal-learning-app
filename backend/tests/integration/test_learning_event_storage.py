import copy
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic, sleep
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from learning_llm_helpers import grading_response
from sqlalchemy import delete, event, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data
from test_quiz_outcome_storage import (
    case as case,
)
from test_quiz_outcome_storage import (
    clocked_item as clocked_item,
)
from test_quiz_outcome_storage import (
    grade,
    invalidate,
    mcq,
    ungraded,
)
from test_quiz_outcome_storage import (
    prepared as prepared,
)
from test_quiz_outcome_storage import (
    public_item as public_item,
)
from test_quiz_outcome_storage import (
    running as running,
)
from test_quiz_response_input import submission

from personal_learning_app import quiz_outcome_storage
from personal_learning_app.learning import LearningObservation, replay_learning
from personal_learning_app.learning_event_storage import get_learning_events
from personal_learning_app.learning_llm import validate_grading_output
from personal_learning_app.learning_models import (
    Base,
    GradingJob,
    GradingOutcome,
    LearningControl,
    LearningEvent,
    QuizItem,
    QuizResponse,
)
from personal_learning_app.quiz_grading_storage import prepare_grading_restore
from personal_learning_app.quiz_outcome_storage import (
    _lock_context,
    record_invalidated_outcome,
    store_subjective_outcome,
)
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    prepare_generation_restore,
    register_today_generation,
)
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


def wait_for_control(engine, future):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        with engine.connect() as connection:
            waiting = connection.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE datname=current_database() "
                    "AND pid<>pg_backend_pid() AND wait_event_type='Lock' "
                    "AND query LIKE '%learning_control%')"
                )
            )
        if waiting:
            return
        assert not future.done()
        sleep(0.02)
    pytest.fail("Expected actual PostgreSQL learning_control lock contention")


@pytest.mark.parametrize("prepared", [False], indirect=True)
class TestMcqEvents:
    @pytest.mark.parametrize("pending_flag", [False, True])
    def test_unpublished_source_blocks_generation_even_without_pending_flag(
        self, clocked_item, pending_flag
    ):
        p = clocked_item
        with p.engine.begin() as connection:
            connection.execute(
                update(LearningControl).values(
                    source_version=1, projection_rebuild_required=pending_flag
                )
            )
        before = database_state(p.engine)
        with (
            pytest.raises(QuizStorageError, match="LEARNING_STATE_PENDING"),
            Session(p.engine) as session,
            session.begin(),
        ):
            register_today_generation(session, None)
        assert database_state(p.engine) == before

    def test_original_learning_input_and_receipt_are_preserved(self, clocked_item):
        p = clocked_item
        value = submission(answer={"format": "MCQ", "choice_id": "B"})
        identifier = mcq(p, value)
        before = database_state(p.engine)
        assert mcq(p, value) == identifier and database_state(p.engine) == before
        with Session(p.engine) as session:
            outcome = session.get(GradingOutcome, identifier)
            response = session.get(QuizResponse, outcome.response_id)
            item = session.get(QuizItem, p.item_id)
            (stored,) = get_learning_events(session, response.id)
            observation = LearningObservation.model_validate_json(
                json.dumps(stored.data["observation"])
            )
            assert stored.source_version == 1 and stored.receipt_seq == response.receipt_seq == 1
            assert (
                observation.response_id == response.id
                and observation.accepted_at == response.accepted_at
            )
            assert (
                observation.parameters.model_dump(mode="json")
                == response.input_snapshot["parameters"]
            )
            assert (
                observation.unit.model_dump(mode="json") == response.input_snapshot["slot"]["unit"]
            )
            assert (
                observation.recipe.model_dump(mode="json")
                == response.input_snapshot["slot"]["recipe"]
            )
            assert observation.item_estimated_b == item.estimated_b
            assert observation.score == 0 and observation.max_score == 1 and observation.valid
            assert (
                observation.confidence == response.confidence
                and observation.contribution_weight == 1
            )
            assert stored.outcome_id == outcome.id
            control = session.get(LearningControl, 1)
            assert control.source_version == 1 and control.published_source_version == 0
            assert control.projection_rebuild_required and not control.recovery_required
            assert replay_learning([observation]).units[0].incorrect_count == 1

    @pytest.mark.parametrize("phase", ["event", "version", "date", "commit"])
    def test_event_failure_rolls_back_answer_result_counter_and_version(
        self, clocked_item, monkeypatch, phase
    ):
        p = clocked_item
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT INTO learning_events"):
                if phase == "event":
                    raise RuntimeError("injected")
                if phase == "date":
                    monkeypatch.setattr(
                        quiz_outcome_storage, "_now", lambda _: p.now + timedelta(days=1)
                    )
            if phase == "version" and statement.startswith(
                "UPDATE learning_control SET source_version"
            ):
                raise RuntimeError("injected")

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

    def test_legacy_result_is_not_automatically_backfilled(self, clocked_item):
        p = clocked_item
        value = submission()
        mcq(p, value)
        with p.engine.begin() as connection:
            connection.execute(delete(LearningEvent))
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="LEARNING_EVENT_MISSING"):
            mcq(p, value)
        assert database_state(p.engine) == before


@pytest.mark.parametrize("prepared", [True], indirect=True)
class TestSubjectiveEvents:
    def test_late_result_keeps_receipt_order_instead_of_arrival_version(self, running):
        p = running
        with p.engine.begin() as connection:
            connection.execute(update(QuizResponse).values(receipt_seq=9))
            connection.execute(update(LearningControl).values(next_receipt_seq=10))
        identifier = grade(p)
        with Session(p.engine) as session:
            (stored,) = get_learning_events(session, p.response_id)
            assert stored.source_version == 1 and stored.receipt_seq == 9
            assert stored.data["observation"]["receipt_seq"] == 9
            assert stored.data["observation"]["accepted_at"] == p.now.isoformat().replace(
                "+00:00", "Z"
            )
            assert stored.outcome_id == identifier

    @pytest.mark.parametrize("kind", ["UNCERTAIN", "ATTEMPTS_EXHAUSTED", "BUDGET_UNAVAILABLE"])
    def test_ungraded_results_never_create_graded_events(self, running, kind):
        p = running
        if kind == "UNCERTAIN":
            grade(p, validate_grading_output(p.request, grading_response(uncertain=True)))
        else:
            ungraded(p, kind)
        with Session(p.engine) as session:
            assert get_learning_events(session, p.response_id) == ()
            assert session.get(LearningControl, 1).source_version == 0

    @pytest.mark.parametrize("phase", ["event", "version", "finish", "commit"])
    def test_failures_preserve_answer_and_roll_back_result_event_job(self, running, phase):
        p = running
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if (
                (phase == "event" and statement.startswith("INSERT INTO learning_events"))
                or (
                    phase == "version"
                    and statement.startswith("UPDATE learning_control SET source_version")
                )
                or (phase == "finish" and statement.startswith("UPDATE grading_jobs"))
            ):
                raise RuntimeError("injected")

        def fail_commit(connection):
            raise RuntimeError("injected")

        event.listen(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.listen(p.engine, "commit", fail_commit)
        try:
            with pytest.raises(RuntimeError, match="injected"):
                grade(p)
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
            if phase == "commit":
                event.remove(p.engine, "commit", fail_commit)
        assert database_state(p.engine) == before

    def test_exclusion_preserves_original_score_and_is_idempotent_under_restore(self, running):
        p = running
        grade(p)
        with p.engine.begin() as connection:
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        prepare_restore(p.engine)
        original = database_state(p.engine)
        invalidate(p)
        before = database_state(p.engine)
        invalidate(p)
        assert database_state(p.engine) == before
        assert before["grading_outcomes"] == original["grading_outcomes"]
        with Session(p.engine) as session:
            graded, excluded = get_learning_events(session, p.response_id)
            assert (graded.source_version, excluded.source_version) == (1, 2)
            assert excluded.data["observation"]["score"] == graded.data["observation"]["score"] == 2
            assert excluded.data["observation"]["valid"] is False
            assert excluded.data["invalidation"]["reason"] == "WITHDRAWN"
            control = session.get(LearningControl, 1)
            assert (
                control.source_version == 2
                and control.recovery_required
                and control.projection_rebuild_required
            )

    def test_pending_invalidation_records_no_zero_score(self, running):
        p = running
        with p.engine.begin() as connection:
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
        invalidate(p)
        with Session(p.engine) as session:
            (stored,) = get_learning_events(session, p.response_id)
            assert stored.event_type == "EXCLUDED" and stored.data["observation"]["score"] is None
            assert stored.data["observation"]["valid"] is False

    @pytest.mark.parametrize("phase", ["event", "version"])
    def test_invalidation_and_exclusion_fail_together(self, running, phase):
        p = running
        before = database_state(p.engine)

        def fail(connection, cursor, statement, parameters, context, executemany):
            if (phase == "event" and statement.startswith("INSERT INTO learning_events")) or (
                phase == "version"
                and statement.startswith("UPDATE learning_control SET source_version")
            ):
                raise RuntimeError("injected")

        event.listen(p.engine, "before_cursor_execute", fail)
        try:
            with (
                pytest.raises(RuntimeError, match="injected"),
                Session(p.engine) as session,
                session.begin(),
            ):
                _lock_context(session, p.response_id)
                session.execute(
                    update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
                )
                record_invalidated_outcome(session, p.response_id)
        finally:
            event.remove(p.engine, "before_cursor_execute", fail)
        assert database_state(p.engine) == before

    def test_existing_subjective_result_requires_its_original_event(self, running):
        p = running
        grade(p)
        with p.engine.begin() as connection:
            connection.execute(delete(LearningEvent))
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="LEARNING_EVENT_MISSING"):
            grade(p)
        assert database_state(p.engine) == before

    def test_duplicate_result_waits_for_commit_and_does_not_add_version(self, running):
        p = running
        with ThreadPoolExecutor(1) as pool:
            with Session(p.engine) as session, session.begin():
                identifier = store_subjective_outcome(
                    session,
                    p.response_id,
                    p.result,
                    execution_token=p.execution_token,
                    recovery_epoch=None,
                ).id
                future = pool.submit(grade, p)
                wait_for_control(p.engine, future)
            assert future.result(timeout=10) == identifier
        with Session(p.engine) as session:
            assert len(get_learning_events(session, p.response_id)) == 1
            assert session.get(LearningControl, 1).source_version == 1

    def test_restore_waits_for_committed_result_and_preserves_event(self, running):
        p = running
        with ThreadPoolExecutor(1) as pool:
            with Session(p.engine) as session, session.begin():
                store_subjective_outcome(
                    session,
                    p.response_id,
                    p.result,
                    execution_token=p.execution_token,
                    recovery_epoch=None,
                )
                future = pool.submit(prepare_restore, p.engine)
                wait_for_control(p.engine, future)
            assert future.result(timeout=10)["blocked_grading_jobs"] == 0
        with Session(p.engine) as session:
            assert session.get(GradingJob, p.grading_id).status == "SUCCEEDED"
            assert len(get_learning_events(session, p.response_id)) == 1
            assert session.get(LearningControl, 1).source_version == 1

    @pytest.mark.parametrize(
        "winner,code",
        [
            ("restore", "RECOVERY_REQUIRED"),
            ("invalidation", "EXECUTION_REPLACED"),
            ("replacement", "EXECUTION_REPLACED"),
        ],
    )
    def test_stale_worker_waits_for_boundary_change_then_rejects_result(
        self, running, winner, code
    ):
        p = running
        with ThreadPoolExecutor(1) as pool:
            with Session(p.engine) as session, session.begin():
                _lock_context(session, p.response_id)
                if winner == "restore":
                    prepare_generation_restore(session)
                    prepare_grading_restore(session)
                elif winner == "invalidation":
                    session.execute(
                        update(QuizItem).values(
                            invalidated_at=p.now, invalidation_reason="WITHDRAWN"
                        )
                    )
                    record_invalidated_outcome(session, p.response_id)
                else:
                    session.execute(update(GradingJob).values(execution_token=uuid4()))
                future = pool.submit(grade, p)
                wait_for_control(p.engine, future)
            with pytest.raises(QuizStorageError, match=code):
                future.result(timeout=10)
        with Session(p.engine) as session:
            assert [e.event_type for e in get_learning_events(session, p.response_id)] == (
                ["EXCLUDED"] if winner == "invalidation" else []
            )

    @pytest.mark.parametrize("change", ["weight", "parameters", "unit"])
    def test_invalid_original_inputs_roll_back_result(self, running, change):
        p = running
        with Session(p.engine) as session, session.begin():
            response = session.get(QuizResponse, p.response_id)
            snapshot = copy.deepcopy(response.input_snapshot)
            if change == "weight":
                snapshot["contribution_weight"] = True
            elif change == "parameters":
                snapshot["parameters"]["mastery_rate"] = 0.9
            else:
                snapshot["slot"]["recipe"]["reasoning_depth"] = 2
            # JSON의 1과 True가 Python 비교에서 같아도 손상된 fixture를 실제 저장합니다.
            session.execute(
                update(QuizResponse)
                .where(QuizResponse.id == p.response_id)
                .values(input_snapshot=snapshot)
            )
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="LEARNING_INPUT_INVALID"):
            grade(p)
        assert database_state(p.engine) == before

    def test_version_exhaustion_rolls_back_but_allows_existing_result(self, running):
        p = running
        with p.engine.begin() as connection:
            connection.execute(update(LearningControl).values(source_version=2**63 - 1))
        before = database_state(p.engine)
        with pytest.raises(QuizStorageError, match="SOURCE_VERSION_EXHAUSTED"):
            grade(p)
        assert database_state(p.engine) == before
        with p.engine.begin() as connection:
            connection.execute(update(LearningControl).values(source_version=0))
        identifier = grade(p)
        with p.engine.begin() as connection:
            connection.execute(update(LearningControl).values(source_version=2**63 - 1))
        before = database_state(p.engine)
        assert grade(p) == identifier and database_state(p.engine) == before

    def test_read_is_side_effect_free_and_preserves_dirty_event(self, running):
        p = running
        with Session(p.engine) as session:
            session.add(LearningEvent())
            assert get_learning_events(session, p.response_id) == () and len(session.new) == 1
        grade(p)
        with Session(p.engine) as session, session.begin():
            (stored,) = get_learning_events(session, p.response_id)
            stored.receipt_seq = 10
            with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
                get_learning_events(session, p.response_id)
            assert stored.receipt_seq == 10
            session.rollback()

    @pytest.mark.parametrize(
        "change",
        [
            {"event_type": "OTHER"},
            {"source_version": 0},
            {"receipt_seq": 0},
            {"data": {"schema_version": None}},
        ],
    )
    def test_database_rejects_invalid_events(self, running, change):
        p = running
        grade(p)
        before = database_state(p.engine)
        with pytest.raises(IntegrityError), p.engine.begin() as connection:
            connection.execute(update(LearningEvent).values(**change))
        assert database_state(p.engine) == before

    @pytest.mark.parametrize("constraint", ["cause", "version"])
    def test_database_rejects_duplicate_causes_and_versions(self, running, constraint):
        p = running
        grade(p)
        before = database_state(p.engine)
        values = copy.deepcopy(before["learning_events"][0])
        values["id"] = uuid4()
        if constraint == "cause":
            values["source_version"] = 2
        else:
            values["event_type"] = values["data"]["event_type"] = "EXCLUDED"
            values["data"]["observation"]["valid"] = False
            values["data"]["invalidation"] = {"at": p.now.isoformat(), "reason": "WITHDRAWN"}
        with pytest.raises(IntegrityError) as error, p.engine.begin() as connection:
            connection.execute(LearningEvent.__table__.insert().values(**values))
        assert error.value.orig.diag.constraint_name == "learning_events_" + constraint
        assert database_state(p.engine) == before

    @pytest.mark.parametrize(
        "values",
        [{"source_version": -1}, {"published_source_version": -1}, {"published_source_version": 1}],
    )
    def test_database_rejects_invalid_control_versions(self, running, values):
        p = running
        before = database_state(p.engine)
        with pytest.raises(IntegrityError) as error, p.engine.begin() as connection:
            connection.execute(update(LearningControl).values(**values))
        assert error.value.orig.diag.constraint_name == "learning_control_versions"
        assert database_state(p.engine) == before


def test_migration_preserves_old_results_without_automatic_events(
    database_engine, migration_command
):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(database_engine, include_outcomes=True)
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0011_grading_outcomes"],
        check=True,
        capture_output=True,
    )
    before = database_state(database_engine, reflect=True)
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    before["learning_control"][0].update(source_version=0, published_source_version=0)
    assert database_state(database_engine) == before | {
        "learning_events": [],
        "learning_replay_jobs": [],
        "learning_unit_states": [],
        "recipe_states": [],
    }
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_failed_migration_keeps_previous_revision_and_columns(database_engine, migration_command):
    subprocess.run(
        migration_command[:-1] + ["0011_grading_outcomes"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE learning_events (marker integer)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0011_grading_outcomes"
        )
        assert (
            connection.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name='learning_control' AND column_name='source_version'"
                )
            )
            == 0
        )
