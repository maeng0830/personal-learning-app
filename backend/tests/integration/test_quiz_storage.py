import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from quiz_helpers import generation_plan
from sqlalchemy import delete, event, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_storage import apply, document_for, register
from test_learning_storage import RECIPE, UNIT

from personal_learning_app import quiz_storage
from personal_learning_app.auth import AdminCredential, initialize_admin
from personal_learning_app.learning_models import (
    Base,
    DailySession,
    LearningControl,
    QuizGenerationJob,
)
from personal_learning_app.learning_storage import ensure_generation_recipe, ensure_learning_unit
from personal_learning_app.quiz import GenerationPlan, session_window
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    get_daily_generation,
    get_today_generation,
    register_today_generation,
)
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


def state(engine):
    with engine.connect() as connection:
        return {
            model.__tablename__: list(
                connection.execute(
                    select(model.__table__).order_by(*model.__table__.primary_key)
                ).mappings()
            )
            for model in (LearningControl, DailySession, QuizGenerationJob)
        }


@pytest.fixture
def clock(migrated_engine, monkeypatch):
    with Session(migrated_engine) as session:
        now = quiz_storage._now(session)
    monkeypatch.setattr(quiz_storage, "_now", lambda _: now)
    return now


def create(engine, plan):
    with Session(engine) as session, session.begin():
        value = register_today_generation(session, plan)
        return value.session.id, value.job.id


def test_migration_is_explicit_preserves_existing_data_and_seeds_only_control(
    database_engine, migration_command, monkeypatch
):
    subprocess.run(
        migration_command[:-1] + ["0006_learning_identities"], check=True, capture_output=True
    )
    initialize_admin(database_engine, "test-only-quiz-migration-password")
    register(database_engine)
    # 이전 스키마의 지식 fixture에는 아직 없는 문항/학습 효과 연동을 실행하지 않습니다.
    with monkeypatch.context() as patch:
        patch.setattr(
            "personal_learning_app.quiz_invalidation.invalidate_import_items", lambda *a, **k: None
        )
        apply(database_engine, document_for())
    with Session(database_engine) as session, session.begin():
        credential = session.get(AdminCredential, 1).password_hash
        unit_id = ensure_learning_unit(session, UNIT).id
        recipe_id = ensure_generation_recipe(session, RECIPE).id
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    before = state(database_engine)
    assert before["daily_sessions"] == before["quiz_generation_jobs"] == []
    assert before["learning_control"] == [
        {
            "id": 1,
            "next_receipt_seq": 1,
            "source_version": 0,
            "published_source_version": 0,
            "recovery_epoch": None,
            "recovery_required": False,
            "projection_rebuild_required": False,
        }
    ]
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0006_learning_identities"],
        check=True,
        capture_output=True,
    )
    subprocess.run(migration_command, check=True, capture_output=True)
    assert state(database_engine) == before
    with Session(database_engine) as session, session.begin():
        assert session.get(AdminCredential, 1).password_hash == credential
        assert ensure_learning_unit(session, UNIT).id == unit_id
        assert ensure_generation_recipe(session, RECIPE).id == recipe_id


def test_migration_failure_rolls_back_tables_seed_and_revision(database_engine, migration_command):
    subprocess.run(
        migration_command[:-1] + ["0006_learning_identities"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE quiz_generation_jobs (marker integer)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.execute(text("SELECT to_regclass('public.learning_control')")).scalar_one()
            is None
        )
        assert (
            connection.execute(text("SELECT to_regclass('public.daily_sessions')")).scalar_one()
            is None
        )
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0006_learning_identities"
        )


def test_read_only_queries_do_not_initialize_or_flush(migrated_engine, clock):
    before = state(migrated_engine)
    with Session(migrated_engine) as session:
        session.add(DailySession())
        value = get_today_generation(session)
        assert value.session_date == session_window(clock)[0]
        assert value.session is value.job is None
        assert get_daily_generation(session, value.session_date).session is None
        assert len(session.new) == 1
    assert state(migrated_engine) == before


@pytest.mark.parametrize("operation", ["get_day", "get_today", "register", "restore"])
@pytest.mark.parametrize("kind", ["session", "job", "control"])
def test_refresh_rejects_unflushed_changes_without_losing_them(
    migrated_engine, clock, operation, kind
):
    daily_id, job_id = create(migrated_engine, generation_plan(clock))
    day = session_window(clock)[0]
    with Session(migrated_engine) as session, session.begin():
        daily = session.get(DailySession, daily_id)
        job = session.get(QuizGenerationJob, job_id)
        control = session.get(LearningControl, 1)
        if kind == "session":
            target, field, value = daily, "generation_status", "RETRY_WAIT"
        elif kind == "job":
            target, field, value = job, "next_run_at", clock + timedelta(hours=1)
        else:
            target, field, value = control, "projection_rebuild_required", True
        target_id = target.id
        setattr(target, field, value)
        before = state(migrated_engine)
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            if operation == "get_day":
                get_daily_generation(session, day)
            elif operation == "get_today":
                get_today_generation(session)
            elif operation == "register":
                register_today_generation(session, None)
            else:
                quiz_storage.prepare_generation_restore(session)
        assert getattr(target, field) == value and session.is_modified(target)
        assert state(migrated_engine) == before
        session.flush()
        assert get_daily_generation(session, day).session.id == daily_id
    with Session(migrated_engine) as session:
        restored = session.get(type(target), target_id)
        assert getattr(restored, field) == value


def test_clean_cached_rows_are_refreshed_from_current_database(migrated_engine, clock):
    daily_id, job_id = create(migrated_engine, generation_plan(clock))
    day = session_window(clock)[0]
    with Session(migrated_engine) as session, session.begin():
        before = get_daily_generation(session, day)
        with migrated_engine.begin() as connection:
            connection.execute(
                update(DailySession)
                .where(DailySession.id == daily_id)
                .values(generation_status="RETRY_WAIT")
            )
            connection.execute(
                update(QuizGenerationJob)
                .where(QuizGenerationJob.id == job_id)
                .values(status="RETRY_WAIT", next_run_at=clock + timedelta(hours=1))
            )
        after = get_daily_generation(session, day)
        assert after.session is before.session and after.job is before.job
        assert after.session.generation_status == after.job.status == "RETRY_WAIT"
        assert after.job.next_run_at == clock + timedelta(hours=1)


def test_registration_keeps_original_snapshot_count_ids_and_backoff(migrated_engine, clock):
    plan = generation_plan(clock, count=5)
    daily_id, job_id = create(migrated_engine, plan)
    first = state(migrated_engine)
    assert first["daily_sessions"][0]["planned_count"] == 5
    assert first["daily_sessions"][0]["deadline_at"] == session_window(clock)[1]
    snapshot = first["quiz_generation_jobs"][0]["input_snapshot"]
    assert GenerationPlan.model_validate_json(json.dumps(snapshot)) == plan
    with Session(migrated_engine) as session, session.begin():
        job = session.get(QuizGenerationJob, job_id)
        job.status = "RETRY_WAIT"
        job.next_run_at = clock + timedelta(hours=1)
        session.get(DailySession, daily_id).generation_status = "RETRY_WAIT"
    before = state(migrated_engine)
    migrated_engine.dispose()
    other = plan.model_copy(update={"prompt_version": "quiz-other"})
    assert create(migrated_engine, other) == (daily_id, job_id)
    assert create(migrated_engine, None) == (daily_id, job_id)
    assert state(migrated_engine) == before


def test_planned_session_without_job_gets_its_first_job(migrated_engine, clock):
    day, end = session_window(clock)
    daily_id = uuid4()
    with Session(migrated_engine) as session, session.begin():
        session.add(DailySession(id=daily_id, session_date=day, deadline_at=end))
    with Session(migrated_engine) as session:
        value = get_today_generation(session)
        assert value.session.id == daily_id and value.job is None
    assert create(migrated_engine, generation_plan(clock))[0] == daily_id
    assert len(state(migrated_engine)["quiz_generation_jobs"]) == 1


@pytest.mark.parametrize(
    "kind",
    ["no_plan", "past_selection", "future_selection", "recovery", "projection", "missing_control"],
)
def test_blocked_registration_does_not_create_rows(migrated_engine, clock, kind):
    plan = generation_plan(clock)
    code = "GENERATION_PLAN_REQUIRED"
    if kind == "no_plan":
        plan = None
    elif kind in {"past_selection", "future_selection"}:
        plan = generation_plan(
            clock + (timedelta(days=-1) if kind == "past_selection" else timedelta(seconds=1))
        )
        code = "SELECTION_EXPIRED"
    else:
        with Session(migrated_engine) as session, session.begin():
            control = session.get(LearningControl, 1)
            if kind == "recovery":
                control.recovery_required = control.projection_rebuild_required = True
                control.recovery_epoch = uuid4()
                code = "RECOVERY_REQUIRED"
            elif kind == "projection":
                control.projection_rebuild_required = True
                code = "LEARNING_STATE_PENDING"
            else:
                session.delete(control)
                code = "CONTROL_NOT_INITIALIZED"
    before = state(migrated_engine)
    with (
        pytest.raises(QuizStorageError, match=code),
        Session(migrated_engine) as session,
        session.begin(),
    ):
        register_today_generation(session, plan)
    assert state(migrated_engine) == before


@pytest.mark.parametrize(
    "job_status,daily_status,generation_status",
    [
        ("SUCCEEDED", "READY", "READY"),
        ("FAILED", "FAILED", "FAILED"),
        ("CANCELLED", "NO_VALID_ITEMS", "EMPTY"),
        ("EXPIRED", "ABANDONED", "EXPIRED"),
    ],
)
def test_final_or_published_generation_is_never_replaced(
    migrated_engine, clock, job_status, daily_status, generation_status
):
    identifiers = create(migrated_engine, generation_plan(clock))
    with Session(migrated_engine) as session, session.begin():
        daily = session.get(DailySession, identifiers[0])
        daily.status, daily.generation_status = daily_status, generation_status
        if daily_status == "READY":
            daily.published_at = clock
        else:
            daily.closed_at, daily.closed_reason = clock, "FINAL_RESULT"
        session.get(QuizGenerationJob, identifiers[1]).status = job_status
    before = state(migrated_engine)
    assert create(migrated_engine, generation_plan(clock)) == identifiers
    assert state(migrated_engine) == before


def test_closed_session_without_job_cannot_be_reopened(migrated_engine, clock):
    day, end = session_window(clock)
    with Session(migrated_engine) as session, session.begin():
        session.add(
            DailySession(
                id=uuid4(),
                session_date=day,
                deadline_at=end,
                status="FAILED",
                generation_status="FAILED",
                closed_at=clock,
                closed_reason="FINAL_RESULT",
            )
        )
    before = state(migrated_engine)
    with (
        pytest.raises(QuizStorageError, match="SESSION_CLOSED"),
        Session(migrated_engine) as session,
        session.begin(),
    ):
        register_today_generation(session, generation_plan(clock))
    assert state(migrated_engine) == before


def test_caller_failure_rolls_back_session_and_job(migrated_engine, clock):
    before = state(migrated_engine)
    with pytest.raises(RuntimeError), Session(migrated_engine) as session, session.begin():
        register_today_generation(session, generation_plan(clock))
        raise RuntimeError("test-only rollback")
    assert state(migrated_engine) == before


def test_midnight_during_registration_rolls_back_both_rows(migrated_engine, clock, monkeypatch):
    before = state(migrated_engine)
    deadline = session_window(clock)[1]
    values = iter([deadline - timedelta(microseconds=1), deadline])
    monkeypatch.setattr(quiz_storage, "_now", lambda _: next(values))
    with (
        pytest.raises(QuizStorageError, match="DATE_CHANGED"),
        Session(migrated_engine) as session,
        session.begin(),
    ):
        register_today_generation(session, generation_plan(deadline - timedelta(microseconds=2)))
    assert state(migrated_engine) == before


def test_new_day_creates_new_session_without_modifying_previous_job(
    migrated_engine, clock, monkeypatch
):
    first = create(migrated_engine, generation_plan(clock))
    before = state(migrated_engine)
    tomorrow = session_window(clock)[1]
    monkeypatch.setattr(quiz_storage, "_now", lambda _: tomorrow)
    second = create(migrated_engine, generation_plan(tomorrow))
    assert first[0] != second[0] and first[1] != second[1]
    after = state(migrated_engine)
    assert all(row in after["daily_sessions"] for row in before["daily_sessions"])
    assert all(row in after["quiz_generation_jobs"] for row in before["quiz_generation_jobs"])


def test_concurrent_registration_converges_without_overwriting_winner(migrated_engine, clock):
    barrier = Barrier(2)
    plans = [generation_plan(clock), generation_plan(clock, count=2)]

    def run(plan):
        barrier.wait(timeout=5)
        return create(migrated_engine, plan)

    with ThreadPoolExecutor(max_workers=2) as executor:
        identifiers = list(executor.map(run, plans))
    assert identifiers[0] == identifiers[1]
    value = state(migrated_engine)
    assert len(value["daily_sessions"]) == len(value["quiz_generation_jobs"]) == 1
    assert value["quiz_generation_jobs"][0]["input_snapshot"] in [
        plan.model_dump(mode="json") for plan in plans
    ]


def test_waiting_registration_continues_after_first_transaction_rolls_back(migrated_engine, clock):
    with Session(migrated_engine) as first:
        first.begin()
        abandoned = register_today_generation(first, generation_plan(clock))
        abandoned_ids = abandoned.session.id, abandoned.job.id
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(create, migrated_engine, generation_plan(clock))
            try:
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    with migrated_engine.connect() as connection:
                        waiting = connection.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                                "AND wait_event_type='Lock' AND query LIKE '%learning_control%')"
                            )
                        ).scalar_one()
                    if waiting:
                        break
                    assert not future.done()
                    sleep(0.02)
                assert waiting
            finally:
                first.rollback()
            identifiers = future.result(timeout=5)
    assert all(new != old for new, old in zip(identifiers, abandoned_ids, strict=True))
    assert len(state(migrated_engine)["quiz_generation_jobs"]) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "OTHER"},
        {"generation_status": "OTHER"},
        {"planned_count": -1},
        {"deadline_at": "wrong"},
        {"status": "FAILED"},
        {"published_at": "now"},
        {"status": "READY"},
        {"closed_at": "now"},
    ],
)
def test_database_rejects_invalid_session_shape(migrated_engine, clock, changes):
    day, end = session_window(clock)
    if changes.get("deadline_at") == "wrong":
        changes = changes | {"deadline_at": end + timedelta(seconds=1)}
    changes = {key: (clock if value == "now" else value) for key, value in changes.items()}
    with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
        connection.execute(
            insert(DailySession).values(
                id=uuid4(), session_date=day, **({"deadline_at": end} | changes)
            )
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "OTHER"},
        {"status": "RUNNING"},
        {"execution_token": "uuid"},
        {"lease_expires_at": "now"},
        {"status": "BLOCKED_BY_RECOVERY"},
        {"recovery_previous_status": "RUNNING"},
        {"recovery_approved_at": "now"},
        {"input_snapshot": []},
        {"input_snapshot": {}},
        {"input_snapshot": {"schema_version": "1"}},
    ],
)
def test_database_rejects_invalid_job_shape(migrated_engine, clock, changes):
    daily_id = create(migrated_engine, generation_plan(clock))[0]
    with migrated_engine.begin() as connection:
        connection.execute(delete(QuizGenerationJob))
    values = {
        key: (uuid4() if value == "uuid" else clock if value == "now" else value)
        for key, value in changes.items()
    }
    with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
        connection.execute(
            insert(QuizGenerationJob).values(
                id=uuid4(),
                session_id=daily_id,
                **({"input_snapshot": generation_plan(clock).model_dump(mode="json")} | values),
            )
        )


@pytest.mark.parametrize("kind", ["session_date", "session_job", "orphan_job", "control"])
def test_database_enforces_unique_and_foreign_keys(migrated_engine, clock, kind):
    daily_id, _ = create(migrated_engine, generation_plan(clock))
    with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
        if kind == "session_date":
            day, end = session_window(clock)
            connection.execute(
                insert(DailySession).values(id=uuid4(), session_date=day, deadline_at=end)
            )
        elif kind == "control":
            connection.execute(insert(LearningControl).values(id=2))
        else:
            connection.execute(
                insert(QuizGenerationJob).values(
                    id=uuid4(),
                    session_id=daily_id if kind == "session_job" else uuid4(),
                    input_snapshot=generation_plan(clock).model_dump(mode="json"),
                )
            )


def test_restore_racing_after_registration_blocks_the_committed_job(migrated_engine, clock):
    with Session(migrated_engine) as first:
        first.begin()
        result = register_today_generation(first, generation_plan(clock))
        job_id = result.job.id
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(prepare_restore, migrated_engine)
            try:
                deadline = monotonic() + 5
                waiting = False
                while monotonic() < deadline:
                    with migrated_engine.connect() as connection:
                        waiting = connection.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                                "AND wait_event_type='Lock' AND query LIKE '%learning_control%')"
                            )
                        ).scalar_one()
                    if waiting:
                        break
                    assert not future.done()
                    sleep(0.02)
                assert waiting
            finally:
                first.commit()
            assert future.result(timeout=5)["blocked_generation_jobs"] == 1
    with Session(migrated_engine) as session:
        assert session.get(QuizGenerationJob, job_id).status == "BLOCKED_BY_RECOVERY"


def test_registration_waiting_for_restore_cannot_bypass_global_hold(migrated_engine, clock):
    paused, release = Event(), Event()

    def pause_after_control_update(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE learning_control"):
            paused.set()
            assert release.wait(timeout=5)

    event.listen(migrated_engine, "after_cursor_execute", pause_after_control_update)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            restoring = executor.submit(prepare_restore, migrated_engine)
            try:
                assert paused.wait(timeout=5)
                registering = executor.submit(create, migrated_engine, generation_plan(clock))
                deadline = monotonic() + 5
                waiting = False
                while monotonic() < deadline:
                    with migrated_engine.connect() as connection:
                        waiting = connection.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                                "AND wait_event_type='Lock' AND query LIKE '%learning_control%')"
                            )
                        ).scalar_one()
                    if waiting:
                        break
                    assert not registering.done()
                    sleep(0.02)
                assert waiting
            finally:
                release.set()
            restoring.result(timeout=5)
            with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
                registering.result(timeout=5)
    finally:
        release.set()
        event.remove(migrated_engine, "after_cursor_execute", pause_after_control_update)
    assert state(migrated_engine)["daily_sessions"] == []
