from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic, sleep
from uuid import uuid4

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import assert_prepared_preserves_data, database_state
from test_knowledge_storage import apply
from test_learning_event_storage import wait_for_control
from test_quiz_generation_execution import ready as ready
from test_quiz_generation_service import client, current_document, invoke
from test_quiz_generation_service import running as running
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import quiz_generation_retry, quiz_generation_service
from personal_learning_app.knowledge_imports import start_import, update_scope
from personal_learning_app.learning_llm import (
    GenerationResult,
    LearningLlmError,
    validate_slot_item,
)
from personal_learning_app.learning_models import DailySession, LearningControl, QuizGenerationJob
from personal_learning_app.quiz_generation_execution import claim_generation
from personal_learning_app.quiz_generation_requests import finish_generation_attempt
from personal_learning_app.quiz_generation_retry import (
    inspect_generation_continuation,
    schedule_generation_continuation,
)
from personal_learning_app.quiz_item_storage import ensure_generation_slots
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def retrying(running, monkeypatch):
    p = running
    monkeypatch.setattr(quiz_generation_retry, "_now", lambda _: p.now)
    monkeypatch.setattr(quiz_generation_retry.random, "uniform", lambda a, b: 0.75)
    return p


def inspect(p):
    with Session(p.engine) as session, session.begin():
        return inspect_generation_continuation(session, p.claim)


def schedule(p):
    with Session(p.engine) as session, session.begin():
        return schedule_generation_continuation(session, p.claim)


def resume(p, scheduled):
    p.now = max(p.now, scheduled.next_run_at)
    with Session(p.engine) as session, session.begin():
        p.claim = claim_generation(session, p.job_id)
    assert p.claim is not None
    selected = inspect(p)
    assert selected.action == "CALL" and selected.request_id == scheduled.request_id
    assert selected.next_run_at == scheduled.next_run_at
    p.request_id, p.attempt_id = selected.request_id, uuid4()
    return selected


def test_inspection_is_read_only_and_initial_request_is_registered_once_without_a_call(retrying):
    p = retrying
    before = database_state(p.engine)
    assert inspect(p).action == "NEW_REQUEST"
    assert database_state(p.engine) == before
    result = schedule(p)
    after = database_state(p.engine)
    assert result.action == "RETRY_WAIT" and result.next_run_at == p.now
    assert len(after["generation_requests"]) == 1 and not after["generation_attempts"]
    assert after["generation_request_slots"][0]["quality_round"] == 1
    assert after["quiz_generation_jobs"][0]["execution_token"] is None
    assert after["daily_sessions"][0]["generation_status"] == "RETRY_WAIT"
    with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
        schedule(p)
    assert database_state(p.engine) == after
    resume(p, result)
    assert invoke(p, client(p)).item_ids
    assert schedule(p).action == "COMPLETE"


def test_unstarted_request_audit_time_does_not_override_persisted_schedule(retrying):
    p = retrying

    def audit_time(conn, statement, multiparams, params, execution_options):
        if getattr(statement, "is_insert", False) and statement.table.name == "generation_requests":
            statement = statement.values(created_at=p.now + timedelta(hours=1))
        return statement, multiparams, params

    event.listen(p.engine, "before_execute", audit_time, retval=True)
    try:
        scheduled = schedule(p)
    finally:
        event.remove(p.engine, "before_execute", audit_time)
    assert database_state(p.engine)["generation_requests"][0]["created_at"] > scheduled.next_run_at
    resume(p, scheduled)
    assert invoke(p, client(p)).item_ids


@pytest.mark.parametrize("retry_after,delay", [(None, 2.75), (10, 10)])
def test_transport_schedule_preserves_request_jitter_and_retry_after_across_new_sessions(
    retrying, monkeypatch, retry_after, delay
):
    p = retrying
    invoke(p, client(p, error=LearningLlmError("RATE_LIMITED", retry_after_seconds=retry_after)))
    original = p.request_id
    before = database_state(p.engine)
    result = schedule(p)
    assert result.request_id == original and result.next_run_at == p.now + timedelta(seconds=delay)
    after = database_state(p.engine)
    for name in ("generation_requests", "generation_request_slots", "generation_attempts"):
        assert after[name] == before[name]
    p.now = result.next_run_at - timedelta(microseconds=1)
    with Session(p.engine) as session, session.begin():
        assert claim_generation(session, p.job_id) is None
    # 새 연결에서도 대기 시각을 난수로 재계산하지 않습니다.
    monkeypatch.setattr(
        quiz_generation_retry.random, "uniform", lambda *args: pytest.fail("redraw")
    )
    resume(p, result)
    assert p.request_id == original
    assert invoke(p, client(p)).item_ids
    done = schedule(p)
    assert done.action == "COMPLETE" and not done.excluded_slot_nos
    assert [
        a["attempt_no"]
        for a in sorted(
            database_state(p.engine)["generation_attempts"], key=lambda a: a["attempt_no"]
        )
    ] == [1, 2]


@pytest.mark.parametrize("jitter", [0, 1])
def test_jitter_uses_bounded_backoff_without_changing_saved_attempt(retrying, monkeypatch, jitter):
    p = retrying
    monkeypatch.setattr(quiz_generation_retry.random, "uniform", lambda *args: jitter)
    invoke(p, client(p, error=LearningLlmError("TIMEOUT")))
    before = database_state(p.engine)["generation_attempts"]
    assert schedule(p).next_run_at == p.now + timedelta(seconds=2 + jitter)
    assert database_state(p.engine)["generation_attempts"] == before


def test_request_failure_exhaustion_never_creates_another_quality_request(retrying):
    p = retrying
    identifier = p.request_id
    for number in range(1, 4):
        invoke(p, client(p, error=LearningLlmError("TRANSIENT_ERROR")))
        result = schedule(p)
        if number < 3:
            resume(p, result)
            assert p.request_id == identifier
    after = database_state(p.engine)
    assert result.action == "COMPLETE" and result.excluded_slot_nos == (1,)
    assert after["quiz_slots"][0]["status"] == "EXCLUDED"
    assert len(after["generation_requests"]) == 1 and len(after["generation_attempts"]) == 3
    assert schedule(p) == result and database_state(p.engine) == after
    llm = client(p)
    p.request_id, p.attempt_id = uuid4(), uuid4()
    with pytest.raises(QuizStorageError, match="SLOT_CLOSED"):
        invoke(p, llm)
    assert not llm.calls and database_state(p.engine) == after


@pytest.mark.parametrize(
    "code", ["PERMANENT_ERROR", "NOT_CONFIGURED", "SCRIPT_EXHAUSTED", "UNEXPECTED_REQUEST"]
)
def test_permanent_failure_excludes_slot_without_retry_or_request_reset(retrying, code):
    p = retrying
    invoke(p, client(p, error=LearningLlmError(code)))
    before = database_state(p.engine)
    result = schedule(p)
    after = database_state(p.engine)
    assert result.action == "COMPLETE" and result.excluded_slot_nos == (1,)
    assert after["generation_attempts"] == before["generation_attempts"]
    assert after["generation_requests"] == before["generation_requests"]
    assert after["quiz_slots"][0]["status"] == "EXCLUDED"
    assert after["quiz_generation_jobs"] == before["quiz_generation_jobs"]


def test_quality_failures_register_new_requests_only_until_round_three(retrying):
    p = retrying
    identifiers = []
    for number in range(1, 4):
        identifiers.append(p.request_id)
        invoke(p, client(p, items=[]))
        result = schedule(p)
        if number < 3:
            assert result.request_id not in identifiers
            resume(p, result)
    after = database_state(p.engine)
    assert result.action == "COMPLETE" and result.excluded_slot_nos == (1,)
    assert len(after["generation_requests"]) == 3
    assert sorted(r["quality_round"] for r in after["generation_request_slots"]) == [1, 2, 3]
    assert all(r["attempt_no"] == 1 for r in after["generation_attempts"])


def test_partial_success_keeps_draft_and_schedules_only_failed_slot(retrying):
    p = retrying
    first = p.plan.slots[0]
    second = first.model_copy(
        update={
            "slot_no": 2,
            "unit": first.unit.model_copy(update={"objective": "UNDERSTAND"}),
            "recipe": first.recipe.model_copy(update={"objective": "UNDERSTAND"}),
        }
    )
    p.plan = p.plan.model_copy(update={"slots": (first, second)})
    with Session(p.engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(input_snapshot=p.plan.model_dump(mode="json"))
        )
        session.execute(update(DailySession).values(planned_count=2))
        ensure_generation_slots(session, p.job_id)
    invoke(p, client(p), slot_nos=(1, 2))
    before = database_state(p.engine)
    next_call = schedule(p)
    assert next_call.slot_nos == (2,) and next_call.request_id != p.request_id
    resume(p, next_call)
    assert invoke(
        p,
        client(p, items=[generated_item(2, question="두 번째 개발용 질문입니다.")]),
        slot_nos=(2,),
    ).item_ids
    assert schedule(p).action == "COMPLETE"
    after = database_state(p.engine)
    assert before["quiz_items"][0] in after["quiz_items"]
    assert len(after["quiz_items"]) == len(after["generation_requests"]) == 2
    assert after["daily_sessions"][0]["published_at"] is None


def test_current_started_attempt_blocks_release_but_reclaimed_unknown_attempt_can_continue(
    retrying,
):
    p = retrying
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1,))
    before = database_state(p.engine)
    assert schedule(p).action == "IN_PROGRESS" and database_state(p.engine) == before
    p.now += timedelta(seconds=61)
    with Session(p.engine) as session, session.begin():
        p.claim = claim_generation(session, p.job_id)
    next_call = schedule(p)
    assert next_call.request_id == p.request_id and next_call.next_run_at == p.now
    resume(p, next_call)
    assert invoke(p, client(p)).item_ids
    after = database_state(p.engine)
    assert sorted(a["status"] for a in after["generation_attempts"]) == ["RESPONDED", "STARTED"]
    assert len(after["generation_requests"]) == 1


def test_three_lost_started_attempts_remain_used_and_are_not_reset(retrying):
    p = retrying
    for _ in range(3):
        quiz_generation_service._prepare(p.engine, p.claim, p.request_id, uuid4(), (1,))
        p.now += timedelta(seconds=61)
        with Session(p.engine) as session, session.begin():
            p.claim = claim_generation(session, p.job_id)
    result = schedule(p)
    after = database_state(p.engine)
    assert result.action == "COMPLETE" and result.excluded_slot_nos == (1,)
    assert len(after["generation_attempts"]) == 3
    assert all(a["status"] == "STARTED" for a in after["generation_attempts"])
    assert len(after["generation_requests"]) == 1


@pytest.mark.parametrize("delay", [None, 120])
def test_no_reservation_is_created_when_next_call_cannot_fit_before_midnight(retrying, delay):
    p = retrying
    with Session(p.engine) as session:
        deadline = session.get(DailySession, p.daily_id).deadline_at
    p.now = deadline - timedelta(seconds=20 if delay is None else 60)
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(lease_expires_at=deadline))
    if delay is not None:
        invoke(p, client(p, error=LearningLlmError("RATE_LIMITED", retry_after_seconds=delay)))
    before = database_state(p.engine)
    assert schedule(p).action == "DEADLINE"
    assert database_state(p.engine) == before


def test_new_generation_call_cannot_bypass_persisted_job_wait_time(retrying):
    p = retrying
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob).values(next_run_at=p.now + timedelta(seconds=5))
        )
    before = database_state(p.engine)
    llm = client(p)
    with pytest.raises(QuizStorageError, match="GENERATION_RETRY_NOT_DUE"):
        invoke(p, llm)
    assert not llm.calls and database_state(p.engine) == before


@pytest.mark.parametrize("change", ["date", "lease", "pending", "epoch"])
def test_date_and_execution_boundaries_do_not_reschedule_or_rewrite_history(retrying, change):
    p = retrying
    invoke(p, client(p, error=LearningLlmError("TIMEOUT")))
    if change in {"date", "lease"}:
        p.now += timedelta(days=1) if change == "date" else timedelta(seconds=61)
    else:
        with p.engine.begin() as connection:
            connection.execute(
                update(LearningControl).values(
                    **(
                        {"projection_rebuild_required": True}
                        if change == "pending"
                        else {"recovery_epoch": uuid4()}
                    )
                )
            )
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError, match="DATE_CHANGED|EXECUTION_REPLACED|LEARNING_STATE_PENDING"
    ):
        schedule(p)
    assert database_state(p.engine) == before


def test_restore_and_new_full_preserve_request_rounds_jitter_and_recovery_hold(retrying):
    p = retrying
    invoke(p, client(p, error=LearningLlmError("TIMEOUT")))
    planned = schedule(p)
    before = database_state(p.engine)
    prepare_restore(p.engine)
    after = database_state(p.engine)
    assert_prepared_preserves_data(before, after)
    assert after["quiz_generation_jobs"][0]["next_run_at"] == planned.next_run_at
    assert after["quiz_generation_jobs"][0]["recovery_previous_status"] == "RETRY_WAIT"
    apply(p.engine, current_document(p))
    final = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
        schedule(p)
    assert database_state(p.engine) == final
    assert final["quiz_generation_jobs"] == after["quiz_generation_jobs"]
    for table in ("generation_requests", "generation_request_slots", "generation_attempts"):
        assert final[table] == before[table]


@pytest.mark.parametrize(
    "phase",
    ["request", "next_time", "release", "session", "commit", "lease", "date", "gate", "window"],
)
def test_reservation_failures_roll_back_new_request_wait_time_and_both_statuses(
    retrying, monkeypatch, phase
):
    p = retrying
    if phase == "window":
        with Session(p.engine) as session:
            deadline = session.get(DailySession, p.daily_id).deadline_at
        p.now = deadline - timedelta(seconds=60)
        with p.engine.begin() as connection:
            connection.execute(update(QuizGenerationJob).values(lease_expires_at=deadline))
    invoke(p, client(p, items=[]))
    before = database_state(p.engine)
    reached = []
    statements = {
        "request": "INSERT INTO generation_request_slots",
        "next_time": "UPDATE quiz_generation_jobs SET next_run_at",
        "release": "UPDATE quiz_generation_jobs SET status",
        "session": "UPDATE daily_sessions",
    }

    def write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(statements.get(phase, "never")):
            reached.append(True)
            raise RuntimeError("injected reservation failure")

    def wrote(conn, cursor, statement, parameters, context, executemany):
        if phase in {"lease", "date", "window"} and statement.startswith(
            "UPDATE quiz_generation_jobs SET next_run_at"
        ):
            reached.append(True)
            p.now += (
                timedelta(seconds=20)
                if phase == "window"
                else timedelta(seconds=61)
                if phase == "lease"
                else timedelta(days=1)
            )

    def commit(connection):
        reached.append(True)
        raise RuntimeError("injected reservation failure")

    original = quiz_generation_retry._check_current_knowledge
    gates = []

    def gate(*args):
        original(*args)
        gates.append(True)
        if len(gates) == 2:
            reached.append(True)
            raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")

    event.listen(p.engine, "before_cursor_execute", write)
    event.listen(p.engine, "after_cursor_execute", wrote)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    if phase == "gate":
        monkeypatch.setattr(quiz_generation_retry, "_check_current_knowledge", gate)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            schedule(p)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", write)
        event.remove(p.engine, "after_cursor_execute", wrote)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("rollback", [False, True])
def test_concurrent_reservations_commit_once_or_continue_after_rollback(retrying, rollback):
    p = retrying
    invoke(p, client(p, items=[]))
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = schedule_generation_continuation(session, p.claim)
            future = pool.submit(schedule, p)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                with p.engine.connect() as connection:
                    waiting = connection.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND wait_event_type='Lock')"
                        )
                    )
                if waiting:
                    break
                assert not future.done()
                sleep(0.01)
            assert waiting
            if rollback:
                session.rollback()
        if rollback:
            assert future.result(timeout=10).request_id != first.request_id
        else:
            with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
                future.result(timeout=10)
    after = database_state(p.engine)
    assert len(after["generation_requests"]) == len(after["generation_request_slots"]) == 2
    assert after["quiz_generation_jobs"][0]["status"] == "RETRY_WAIT"


def test_state_commit_while_scheduler_waits_prevents_stale_reservation(retrying):
    p = retrying
    invoke(p, client(p, error=LearningLlmError("TIMEOUT")))
    before = database_state(p.engine)
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            control = session.scalar(select(LearningControl).with_for_update())
            future = pool.submit(schedule, p)
            wait_for_control(p.engine, future)
            control.projection_rebuild_required = True
        with pytest.raises(QuizStorageError, match="LEARNING_STATE_PENDING"):
            future.result(timeout=10)
    after = database_state(p.engine)
    assert {k: v for k, v in after.items() if k != "learning_control"} == {
        k: v for k, v in before.items() if k != "learning_control"
    }


@pytest.mark.parametrize("change", ["disabled", "syncing", "withdrawn"])
def test_current_gate_rejection_rolls_back_quality_request_and_reservation(retrying, change):
    p = retrying
    invoke(p, client(p, items=[]))
    if change in {"disabled", "syncing"}:
        with Session(p.engine) as session, session.begin():
            if change == "disabled":
                update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
            else:
                start_import(session, "knowledge-r43")
    else:
        value = current_document(p)
        value["claims"][1]["verification"].update(
            revision=2, status="CONTRADICTED", record_id="verification:demo:withdrawn:2"
        )
        apply(p.engine, value)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_KNOWLEDGE_PENDING"):
        schedule(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("phase", ["write", "commit", "lease", "date"])
def test_exclusion_failures_preserve_slot_and_original_attempt(retrying, phase):
    p = retrying
    invoke(p, client(p, error=LearningLlmError("PERMANENT_ERROR")))
    before = database_state(p.engine)
    reached = []

    def write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE quiz_slots"):
            reached.append(True)
            if phase == "write":
                raise RuntimeError("injected exclusion failure")

    def wrote(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE quiz_slots") and phase in {"lease", "date"}:
            p.now += timedelta(seconds=61) if phase == "lease" else timedelta(days=1)

    def commit(connection):
        raise RuntimeError("injected exclusion failure")

    event.listen(p.engine, "before_cursor_execute", write)
    event.listen(p.engine, "after_cursor_execute", wrote)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            schedule(p)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", write)
        event.remove(p.engine, "after_cursor_execute", wrote)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


def test_unregistered_slots_are_bounded_to_four_and_validated_slots_are_not_repeated(retrying):
    p = retrying
    objectives = ["RECALL", "UNDERSTAND", "COMPARE", "APPLY", "ANALYZE"]
    value = current_document(p)
    value["concepts"][0]["learning_objectives"] = objectives
    apply(p.engine, value)
    first = p.plan.slots[0]
    slots = tuple(
        first.model_copy(
            update={
                "slot_no": number,
                "unit": first.unit.model_copy(update={"objective": objective}),
                "recipe": first.recipe.model_copy(update={"objective": objective}),
            }
        )
        for number, objective in enumerate(objectives, 1)
    )
    p.plan = p.plan.model_copy(update={"slots": slots})
    with Session(p.engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(input_snapshot=p.plan.model_dump(mode="json"))
        )
        session.execute(update(DailySession).values(planned_count=5))
        ensure_generation_slots(session, p.job_id)
    first_call = schedule(p)
    assert first_call.slot_nos == (1, 2, 3, 4)
    resume(p, first_call)
    invoke(
        p,
        client(p, items=[generated_item(n, question=f"개발용 질문 {n}") for n in (1, 2, 3, 4)]),
        slot_nos=(1, 2, 3, 4),
    )
    second_call = schedule(p)
    assert second_call.slot_nos == (5,)
    resume(p, second_call)
    invoke(p, client(p, items=[generated_item(5, question="개발용 질문 5")]), slot_nos=(5,))
    assert schedule(p).action == "COMPLETE"
    after = database_state(p.engine)
    assert len(after["quiz_items"]) == 5
    assert len(after["generation_requests"]) == len(after["generation_attempts"]) == 2


@pytest.mark.parametrize("operation", [inspect, schedule])
def test_response_without_saved_draft_is_held_instead_of_generating_again(retrying, operation):
    p = retrying
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1,))
    with Session(p.engine) as session, session.begin():
        finish_generation_attempt(
            session,
            p.claim,
            p.attempt_id,
            GenerationResult(
                items=(validate_slot_item(p.plan.slots[0], p.output),), failures=(), usage=None
            ),
        )
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_DRAFT_PENDING"):
        operation(p)
    assert database_state(p.engine) == before
