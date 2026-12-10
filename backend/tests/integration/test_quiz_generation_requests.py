import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import (
    assert_prepared_preserves_data,
    database_state,
    seed_restore_data,
)
from test_learning_event_storage import wait_for_control
from test_quiz_generation_execution import ready as ready
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import quiz_generation_requests, quiz_item_storage
from personal_learning_app.learning_llm import (
    GenerationResult,
    LearningLlmError,
    SlotFailure,
    validate_slot_item,
)
from personal_learning_app.learning_models import (
    Base,
    DailySession,
    GenerationAttempt,
    GenerationRequest,
    GenerationRequestSlot,
    QuizGenerationJob,
)
from personal_learning_app.quiz_generation_execution import claim_generation, release_generation
from personal_learning_app.quiz_generation_requests import (
    begin_generation_attempt,
    finish_generation_attempt,
    get_generation_attempt,
    get_generation_request,
    register_generation_request,
)
from personal_learning_app.quiz_item_storage import ensure_generation_slots, store_generated_item
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration
TABLES = ("generation_requests", "generation_request_slots", "generation_attempts")


@pytest.fixture
def requested(ready, monkeypatch):
    p = ready
    monkeypatch.setattr(quiz_generation_requests, "_now", lambda _: p.now)
    with Session(p.engine) as session, session.begin():
        p.claim = claim_generation(session, p.job_id)
        p.request_id = uuid4()
        p.request = register_generation_request(session, p.claim, p.request_id, (1,))
    return p


def register(p, request_id=None, slots=(1,)):
    with Session(p.engine) as session, session.begin():
        return register_generation_request(session, p.claim, request_id or uuid4(), slots)


def begin(p, attempt_id=None, request_id=None):
    with Session(p.engine) as session, session.begin():
        return begin_generation_attempt(
            session, p.claim, request_id or p.request_id, attempt_id or uuid4()
        )


def finish(p, attempt, value):
    with Session(p.engine) as session, session.begin():
        return finish_generation_attempt(session, p.claim, attempt.attempt_id, value).status


def response(p, *, valid=False):
    return GenerationResult(
        items=(validate_slot_item(p.plan.slots[0], p.output),) if valid else (),
        failures=() if valid else (SlotFailure(slot_no=1, code="INVALID_ITEM"),),
        usage=None,
    )


def reclaim(p):
    with Session(p.engine) as session, session.begin():
        release_generation(session, p.claim)
        p.claim = claim_generation(session, p.job_id)


def test_registration_freezes_original_request_and_repeated_id_does_not_consume_round(requested):
    p = requested
    before = database_state(p.engine)
    assert register(p, p.request_id) == p.request
    after = database_state(p.engine)
    assert after == before
    row = after[TABLES[0]][0]
    assert row["id"] == p.request_id and row["job_id"] == p.job_id
    assert row["input_snapshot"] == p.request.model_dump(mode="json")
    assert (
        row["input_hash"]
        == sha256(
            json.dumps(
                row["input_snapshot"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
    )
    assert p.request.slots == p.plan.slots and p.request.prompt_version == p.plan.prompt_version
    assert after[TABLES[1]][0]["quality_round"] == 1
    with pytest.raises(QuizStorageError, match="QUALITY_RETRY_NOT_ALLOWED"):
        register(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("slots", [(), (True,), (0,), (1, 1), (1, 2, 3, 4, 5), [1], (99,)])
def test_request_slot_selection_is_strict_and_bounded(requested, slots):
    p = requested
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_REQUEST_INVALID|SLOT_NOT_FOUND"):
        register(p, slots=slots)
    assert database_state(p.engine) == before


def test_begin_is_a_durable_used_attempt_and_duplicate_key_is_read_only(requested):
    p = requested
    attempt_id = uuid4()
    first = begin(p, attempt_id)
    before = database_state(p.engine)
    duplicate = begin(p, attempt_id)
    assert first.created and not duplicate.created
    assert first.attempt_no == duplicate.attempt_no == 1
    assert first.request == duplicate.request == p.request
    assert database_state(p.engine) == before
    row = before[TABLES[2]][0]
    assert row["status"] == "STARTED" and row["result"] is row["finished_at"] is None
    assert row["execution_token"] == p.claim.execution_token
    with pytest.raises(QuizStorageError, match="GENERATION_ATTEMPT_IN_PROGRESS"):
        begin(p)
    assert database_state(p.engine) == before


def test_unresolved_attempts_survive_reclaim_count_against_limit_and_cannot_be_relabelled(
    requested,
):
    p = requested
    original = p.claim
    attempts = []
    for number in range(1, 4):
        attempt = begin(p)
        assert attempt.attempt_no == number
        attempts.append(attempt)
        reclaim(p)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="COMMUNICATION_ATTEMPTS_EXHAUSTED"):
        begin(p)
    with pytest.raises(QuizStorageError, match="GENERATION_ATTEMPT_CONFLICT"):
        begin(p, attempts[0].attempt_id)
    with pytest.raises(QuizStorageError, match="QUALITY_RETRY_NOT_ALLOWED"):
        register(p)
    current = p.claim
    p.claim = original
    with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
        finish(p, attempts[0], response(p, valid=True))
    p.claim = current
    assert database_state(p.engine) == before
    assert all(r["status"] == "STARTED" for r in before[TABLES[2]])


def test_transport_retries_keep_request_and_quality_round_honor_delay_and_exhaust_at_three(
    requested,
):
    p = requested
    for number in range(1, 4):
        attempt = begin(p)
        assert attempt.attempt_no == number and attempt.request == p.request
        finish(p, attempt, LearningLlmError("RATE_LIMITED", retry_after_seconds=10))
        before = database_state(p.engine)
        if number < 3:
            with pytest.raises(QuizStorageError, match="GENERATION_RETRY_NOT_DUE"):
                begin(p)
            assert database_state(p.engine) == before
            assert before[TABLES[2]][-1]["retry_not_before"] is not None
            p.now += timedelta(seconds=10)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="COMMUNICATION_ATTEMPTS_EXHAUSTED"):
        begin(p)
    with pytest.raises(QuizStorageError, match="QUALITY_RETRY_NOT_ALLOWED"):
        register(p)
    assert len(before[TABLES[0]]) == len(before[TABLES[1]]) == 1
    assert len(before[TABLES[2]]) == 3 and database_state(p.engine) == before


@pytest.mark.parametrize(
    "code", ["NOT_CONFIGURED", "PERMANENT_ERROR", "SCRIPT_EXHAUSTED", "UNEXPECTED_REQUEST"]
)
def test_permanent_failure_cannot_start_another_attempt_or_reset_with_new_request(requested, code):
    p = requested
    finish(p, begin(p), LearningLlmError(code))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_REQUEST_FINISHED"):
        begin(p)
    with pytest.raises(QuizStorageError, match="QUALITY_RETRY_NOT_ALLOWED"):
        register(p)
    assert database_state(p.engine) == before


def test_error_retransmission_preserves_retry_after_and_conflicting_metadata_is_rejected(requested):
    p = requested
    attempt = begin(p)
    value = LearningLlmError("RATE_LIMITED", retry_after_seconds=10)
    finish(p, attempt, value)
    before = database_state(p.engine)
    assert finish(p, attempt, value) == "FAILED"
    assert database_state(p.engine) == before
    row = before[TABLES[2]][0]
    assert row["retry_after_seconds"] == 10
    assert row["retry_not_before"] == p.now + timedelta(seconds=10)
    with pytest.raises(QuizStorageError, match="GENERATION_ATTEMPT_CONFLICT"):
        finish(p, attempt, LearningLlmError("RATE_LIMITED", retry_after_seconds=20))
    assert database_state(p.engine) == before


@pytest.mark.parametrize("code", [None, "INVALID_OUTPUT", "OUTPUT_TOO_LARGE"])
def test_quality_retry_requires_a_normal_invalid_response_and_stops_at_round_three(requested, code):
    p = requested
    for number in range(1, 4):
        attempt = begin(p)
        finish(p, attempt, LearningLlmError(code) if code else response(p))
        with Session(p.engine) as session:
            link = session.scalar(
                select(GenerationRequestSlot).where(
                    GenerationRequestSlot.request_id == p.request_id
                )
            )
            assert link.quality_round == number
        if number < 3:
            new_request = register(p)
            p.request_id = new_request.request_id
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="QUALITY_ATTEMPTS_EXHAUSTED"):
        register(p)
    assert all(row["attempt_no"] == 1 for row in before[TABLES[2]])
    assert database_state(p.engine) == before


def test_valid_result_is_preserved_for_later_draft_storage_and_cannot_be_regenerated(requested):
    p = requested
    attempt = begin(p)
    good = response(p, valid=True)
    assert finish(p, attempt, good) == "RESPONDED"
    before = database_state(p.engine)
    assert finish(p, attempt, good) == "RESPONDED" and database_state(p.engine) == before
    with pytest.raises(QuizStorageError, match="GENERATION_ATTEMPT_CONFLICT"):
        finish(p, attempt, response(p))
    with pytest.raises(QuizStorageError, match="GENERATION_REQUEST_FINISHED"):
        begin(p)
    with pytest.raises(QuizStorageError, match="SLOT_CLOSED"):
        register(p)
    with Session(p.engine) as session, session.begin():
        saved = get_generation_attempt(session, attempt.attempt_id).result
        store_generated_item(
            session,
            p.job_id,
            1,
            saved["items"][0],
            execution_token=p.claim.execution_token,
            recovery_epoch=p.claim.recovery_epoch,
        )
    assert database_state(p.engine)[TABLES[2]] == before[TABLES[2]]


@pytest.mark.parametrize(
    "bad",
    [
        {"items": [], "failures": [], "usage": None},
        {"items": [], "failures": [{"slot_no": True, "code": "INVALID_ITEM"}], "usage": None},
        {"items": [], "failures": [{"slot_no": 99, "code": "INVALID_ITEM"}], "usage": None},
        {"items": [], "failures": [{"slot_no": 1, "code": "RESET"}], "usage": None},
    ],
)
def test_invalid_or_incomplete_result_does_not_complete_or_rewrite_attempt(requested, bad):
    p = requested
    attempt = begin(p)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_RESULT_INVALID"):
        finish(p, attempt, bad)
    assert database_state(p.engine) == before


def test_batch_uses_one_attempt_and_only_failed_slot_advances_quality_round(ready):
    p = ready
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
        p.claim = claim_generation(session, p.job_id)
        p.request_id = uuid4()
        request = register_generation_request(session, p.claim, p.request_id, (2, 1))
    assert request.slots == (first, second)
    attempt = begin(p)
    value = GenerationResult(
        items=(validate_slot_item(first, p.output),),
        failures=(SlotFailure(slot_no=2, code="INVALID_ITEM"),),
        usage=None,
    )
    finish(p, attempt, value)
    next_request = register(p, slots=(2,))
    assert next_request.slots == (second,)
    before = database_state(p.engine)
    assert len(before[TABLES[2]]) == 1
    assert sorted(row["quality_round"] for row in before[TABLES[1]]) == [1, 1, 2]
    with pytest.raises(QuizStorageError, match="SLOT_CLOSED"):
        register(p, slots=(1,))
    with pytest.raises(QuizStorageError, match="GENERATION_REQUEST_CONFLICT"):
        register(p, p.request_id, slots=(1,))
    assert database_state(p.engine) == before


def test_readers_do_not_create_history_or_flush_pending_changes(requested):
    p = requested
    attempt = begin(p)
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        assert get_generation_request(session, uuid4()) is None
        assert get_generation_attempt(session, uuid4()) is None
        current = get_generation_attempt(session, attempt.attempt_id)
        current.attempt_no = 2
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            get_generation_request(session, p.request_id)
        session.rollback()
    assert database_state(p.engine) == before


@pytest.mark.parametrize("rollback", [False, True])
def test_concurrent_request_registration_reuses_one_id_and_round(requested, rollback):
    p = requested
    finish(p, begin(p), response(p))
    request_id = uuid4()
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = register_generation_request(session, p.claim, request_id, (1,))
            future = pool.submit(register, p, request_id)
            wait_for_control(p.engine, future)
            if rollback:
                session.rollback()
        assert future.result(timeout=10) == first
    after = database_state(p.engine)
    assert len(after[TABLES[0]]) == len(after[TABLES[1]]) == 2


def test_restore_preserves_request_rounds_and_started_attempt_without_automatic_resume(requested):
    p = requested
    attempt = begin(p)
    before = database_state(p.engine)
    prepare_restore(p.engine)
    after = database_state(p.engine)
    assert_prepared_preserves_data(before, after)
    for table in TABLES:
        assert after[table] == before[table]
    with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
        finish(p, attempt, response(p))
    assert database_state(p.engine) == after


@pytest.mark.parametrize("rollback", [False, True])
def test_concurrent_attempt_start_uses_one_number_and_only_one_created_ticket(requested, rollback):
    p = requested
    aid = uuid4()
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = begin_generation_attempt(session, p.claim, p.request_id, aid)
            future = pool.submit(begin, p, aid)
            wait_for_control(p.engine, future)
            if rollback:
                session.rollback()
        second = future.result(timeout=10)
    assert first.created and second.created == rollback and second.attempt_no == 1
    assert len(database_state(p.engine)[TABLES[2]]) == 1


@pytest.mark.parametrize("operation", ["register", "begin", "finish"])
@pytest.mark.parametrize("phase", ["write", "commit", "lease", "date"])
def test_failed_mutations_and_post_write_boundaries_roll_back_entire_ledger(
    requested, monkeypatch, operation, phase
):
    p = requested
    attempt = None if operation != "finish" else begin(p)
    # 등록에는 검증 실패 응답 뒤의 다음 품질 요청을 사용합니다.
    if operation == "register":
        finish(p, begin(p), response(p))
    before = database_state(p.engine)
    reached = []
    target = {
        "register": "INSERT INTO generation_request_slots",
        "begin": "UPDATE quiz_slots",
        "finish": "UPDATE generation_attempts",
    }[operation]

    def before_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(target) and phase == "write":
            reached.append(True)
            raise RuntimeError("injected ledger failure")

    def after_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(target) and phase in {"lease", "date"}:
            reached.append(True)

    def commit(conn):
        reached.append(True)
        raise RuntimeError("injected ledger failure")

    if phase in {"lease", "date"}:
        monkeypatch.setattr(
            quiz_item_storage,
            "_now",
            lambda _: (
                p.now + (timedelta(minutes=2) if phase == "lease" else timedelta(days=1))
                if reached
                else p.now
            ),
        )
    event.listen(p.engine, "before_cursor_execute", before_write)
    event.listen(p.engine, "after_cursor_execute", after_write)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            if operation == "register":
                register(p)
            elif operation == "begin":
                begin(p)
            else:
                finish(p, attempt, response(p))
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", before_write)
        event.remove(p.engine, "after_cursor_execute", after_write)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("table", [GenerationRequest, GenerationRequestSlot, GenerationAttempt])
def test_history_cannot_be_deleted_to_reset_limits(requested, table):
    p = requested
    begin(p)
    before = database_state(p.engine)
    with pytest.raises(IntegrityError):
        with p.engine.begin() as connection:
            connection.execute(delete(table))
    assert database_state(p.engine) == before


def test_fixed_inputs_attempt_identity_and_completed_results_cannot_be_updated(requested):
    p = requested
    attempt = begin(p)
    with pytest.raises(IntegrityError):
        with p.engine.begin() as connection:
            connection.execute(update(GenerationAttempt).values(execution_token=uuid4()))
    finish(p, attempt, response(p))
    before = database_state(p.engine)
    for table, values in [
        (GenerationRequest, dict(input_snapshot=p.request.model_dump(mode="json"))),
        (GenerationRequestSlot, dict(quality_round=2)),
        (GenerationAttempt, dict(status="STARTED", finished_at=None, result=None)),
    ]:
        with pytest.raises(IntegrityError):
            with p.engine.begin() as connection:
                connection.execute(update(table).values(**values))
    assert database_state(p.engine) == before


def test_migration_preserves_existing_history_and_adds_no_requests(
    database_engine, migration_command
):
    subprocess.run(migration_command, check=True, capture_output=True)
    seed_restore_data(
        database_engine, include_outcomes=True, include_events=True, include_projection=True
    )
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0014_learning_projection"],
        check=True,
        capture_output=True,
    )
    before = database_state(database_engine, reflect=True)
    subprocess.run(migration_command, check=True, capture_output=True)
    after = database_state(database_engine)
    expected = dict(before)
    expected["learning_replay_jobs"] = [
        row | dict(recovery_heads=None, closed_reason=None)
        for row in before["learning_replay_jobs"]
    ]
    assert all(after[name] == rows for name, rows in expected.items())
    assert all(after[name] == [] for name in TABLES)
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0014_learning_projection"],
        check=True,
        capture_output=True,
    )
    subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(database_engine) == after


def test_failed_migration_rolls_back_new_tables_and_revision(database_engine, migration_command):
    subprocess.run(
        migration_command[:-1] + ["0014_learning_projection"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE generation_attempts (marker integer)"))
    failed = subprocess.run(migration_command, capture_output=True)
    assert failed.returncode != 0
    with database_engine.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "0014_learning_projection"
        )
        assert connection.scalar(text("SELECT to_regclass('generation_requests')")) is None
        assert connection.scalar(text("SELECT to_regclass('generation_request_slots')")) is None
