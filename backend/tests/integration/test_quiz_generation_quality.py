from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import event, text
from test_knowledge_recovery import database_state
from test_quiz_generation_execution import ready as ready
from test_quiz_generation_finalization import add_history, add_second_slot, finish
from test_quiz_generation_retry import resume, schedule
from test_quiz_generation_retry import retrying as retrying
from test_quiz_generation_service import client, invoke
from test_quiz_generation_service import running as running
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import quiz_generation_finalization, quiz_generation_service
from personal_learning_app.learning_llm import (
    GenerationResult,
    LearningLlmError,
    SlotFailure,
    TokenUsage,
    validate_slot_item,
)
from personal_learning_app.learning_models import DailySession
from personal_learning_app.quiz_storage import QuizStorageError

pytestmark = pytest.mark.integration


@pytest.fixture
def quality(retrying, monkeypatch):
    p = retrying
    monkeypatch.setattr(quiz_generation_finalization, "_now", lambda _: p.now)
    return p


@pytest.mark.parametrize("reverse", [False, True])
def test_batch_duplicate_keeps_first_slot_and_records_only_failed_slot(quality, reverse):
    p = quality
    add_second_slot(p)
    values = [generated_item(), generated_item(2)]
    if reverse:
        values.reverse()
    llm = client(p, items=values)
    result = invoke(p, llm, slot_nos=(1, 2))
    after = database_state(p.engine)
    assert result.failed_slot_nos == (2,) and len(result.item_ids) == 1
    attempt = after["generation_attempts"][0]
    assert attempt["status"] == "RESPONDED" and attempt["attempt_no"] == 1
    assert attempt["result"]["items"] == [p.output]
    assert attempt["result"]["failures"] == [{"slot_no": 2, "code": "INVALID_ITEM"}]
    assert attempt["result"]["usage"] is None
    assert sorted((s["slot_no"], s["status"]) for s in after["quiz_slots"]) == [
        (1, "VALIDATED"),
        (2, "GENERATING"),
    ]
    assert len(llm.calls) == 1 and after["daily_sessions"][0]["published_at"] is None


def test_quality_filter_preserves_existing_failures_and_reported_usage(quality):
    p = quality
    add_second_slot(p)
    add_history(p, timedelta(days=1))
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1, 2))
    value = GenerationResult(
        items=(validate_slot_item(p.plan.slots[0], generated_item()),),
        failures=(SlotFailure(slot_no=2, code="MISSING_ITEM"),),
        usage=TokenUsage(input_tokens=123, output_tokens=45),
    )
    result = quiz_generation_service._finish(p.engine, p.claim, p.attempt_id, value)
    after = database_state(p.engine)
    assert result.failed_slot_nos == (1, 2) and not result.item_ids
    attempt = after["generation_attempts"][0]
    assert attempt["status"] == "RESPONDED" and attempt["result"]["items"] == []
    assert attempt["result"]["failures"] == [
        {"slot_no": 1, "code": "INVALID_ITEM"},
        {"slot_no": 2, "code": "MISSING_ITEM"},
    ]
    assert attempt["result"]["usage"] == {"input_tokens": 123, "output_tokens": 45}
    assert len(after["quiz_items"]) == 1


@pytest.mark.parametrize("new_question", [False, True])
def test_quality_retry_preserves_success_and_reaches_ready_or_partial(quality, new_question):
    p = quality
    add_second_slot(p)
    invoke(p, client(p, items=[generated_item(), generated_item(2)]), slot_nos=(1, 2))
    original = database_state(p.engine)
    old_request, old_attempt = p.request_id, p.attempt_id
    for _ in (2, 3):
        next_call = schedule(p)
        assert next_call.slot_nos == (2,) and next_call.request_id != p.request_id
        resume(p, next_call)
        value = generated_item(2, question="다른 개발용 질문입니다." if new_question else None)
        result = invoke(p, client(p, items=[value]), slot_nos=(2,))
        if new_question:
            assert result.item_ids and not result.failed_slot_nos
            break
        assert result.failed_slot_nos == (2,) and not result.item_ids
    final = finish(p)
    after = database_state(p.engine)
    assert final.generation_status == ("READY" if new_question else "PARTIAL")
    assert original["quiz_items"][0] in after["quiz_items"]
    assert (
        next(r for r in after["generation_requests"] if r["id"] == old_request)
        == original["generation_requests"][0]
    )
    assert (
        next(a for a in after["generation_attempts"] if a["id"] == old_attempt)
        == original["generation_attempts"][0]
    )
    assert len(after["generation_requests"]) == (2 if new_question else 3)
    assert all(a["attempt_no"] == 1 for a in after["generation_attempts"])
    assert sorted(
        r["quality_round"]
        for r in after["generation_request_slots"]
        if r["slot_id"] == next(s["id"] for s in after["quiz_slots"] if s["slot_no"] == 2)
    ) == ([1, 2] if new_question else [1, 2, 3])


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
@pytest.mark.parametrize(
    "age,blocked",
    [
        (timedelta(days=29), True),
        (timedelta(days=30) - timedelta(microseconds=1), True),
        (timedelta(days=30), False),
        (timedelta(days=31), False),
    ],
)
def test_recent_publication_is_checked_before_result_and_draft_storage(quality, age, blocked):
    p = quality
    add_history(p, age)
    before = database_state(p.engine)
    result = invoke(p, client(p))
    after = database_state(p.engine)
    assert result.failed_slot_nos == ((1,) if blocked else ())
    assert bool(result.item_ids) is not blocked
    assert len(after["quiz_items"]) == len(before["quiz_items"]) + (0 if blocked else 1)
    assert after["generation_attempts"][0]["status"] == "RESPONDED"
    assert next(s for s in after["quiz_slots"] if s["generation_job_id"] == p.job_id)["status"] == (
        "GENERATING" if blocked else "VALIDATED"
    )


@pytest.mark.parametrize("kind", ["private", "invalidated", "partial"])
def test_exposure_includes_invalidated_and_partial_publications_but_not_private_drafts(
    quality, kind
):
    p = quality
    add_history(
        p, timedelta(days=1), published=kind != "private", invalidated=kind == "invalidated"
    )
    if kind == "partial":
        from sqlalchemy import update

        with p.engine.begin() as connection:
            connection.execute(
                update(DailySession)
                .where(DailySession.id != p.daily_id)
                .values(generation_status="PARTIAL")
            )
    result = invoke(p, client(p))
    assert result.failed_slot_nos == (() if kind == "private" else (1,))


def test_previous_successful_draft_blocks_later_request_despite_display_changes(quality):
    p = quality
    add_second_slot(p)
    first = generated_item(question="API 동작을 설명하세요")
    invoke(p, client(p, items=[first]))
    before = database_state(p.engine)
    p.request_id, p.attempt_id = uuid4(), uuid4()
    second = deepcopy(first)
    second.update(slot_no=2, question="  ａｐｉ\n동작을\t설명하세요 ", correct_choice_id="W")
    second["choices"].reverse()
    for identifier, choice in zip("WXYZ", second["choices"], strict=True):
        choice["choice_id"] = identifier
    result = invoke(p, client(p, items=[second]), slot_nos=(2,))
    after = database_state(p.engine)
    assert result.failed_slot_nos == (2,) and not result.item_ids
    assert after["quiz_items"] == before["quiz_items"]
    assert after["quiz_item_claims"] == before["quiz_item_claims"]


def test_three_recent_duplicate_results_reach_final_failure_without_reset(quality):
    p = quality
    add_history(p, timedelta(days=1))
    identifiers = []
    for number in (1, 2, 3):
        identifiers.append(p.request_id)
        result = invoke(p, client(p))
        assert result.failed_slot_nos == (1,) and not result.item_ids
        if number < 3:
            resume(p, schedule(p))
    final = finish(p)
    after = database_state(p.engine)
    assert final.generation_status == "FAILED" and final.closed_reason == "GENERATION_EXHAUSTED"
    assert len(set(identifiers)) == len(after["generation_requests"]) == 3
    assert sorted(link["quality_round"] for link in after["generation_request_slots"]) == [1, 2, 3]
    assert len(after["quiz_items"]) == 1
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="SESSION_CLOSED"):
        invoke(p, client(p))
    assert database_state(p.engine) == before


def test_transport_retry_becomes_quality_failure_then_new_request_success(quality):
    p = quality
    add_history(p, timedelta(days=1))
    original = p.request_id
    invoke(p, client(p, error=LearningLlmError("TIMEOUT")))
    resume(p, schedule(p))
    assert p.request_id == original
    assert invoke(p, client(p)).failed_slot_nos == (1,)
    resume(p, schedule(p))
    assert p.request_id != original
    invoke(p, client(p, items=[generated_item(question="새로운 개발용 질문입니다.")]))
    assert finish(p).generation_status == "READY"
    after = database_state(p.engine)
    assert sorted(
        a["attempt_no"] for a in after["generation_attempts"] if a["request_id"] == original
    ) == [1, 2]
    assert sorted(link["quality_round"] for link in after["generation_request_slots"]) == [1, 2]


def test_duplicate_submission_does_not_reclassify_saved_success_after_history_changes(
    quality, monkeypatch
):
    p = quality
    llm = client(p)
    first = invoke(p, llm)
    add_history(p, timedelta(days=1))
    before = database_state(p.engine)
    monkeypatch.setattr(
        quiz_generation_service,
        "filter_generation_quality",
        lambda *args: pytest.fail("reclassification"),
    )
    repeated = invoke(p, llm)
    assert not repeated.called and repeated.item_ids == first.item_ids
    assert len(llm.calls) == 1 and database_state(p.engine) == before


@pytest.mark.parametrize(
    "phase", ["quality", "ledger", "item", "claims", "commit", "lease", "date", "gate"]
)
def test_quality_result_and_partial_draft_failures_preserve_started_ledger(
    quality, monkeypatch, phase
):
    p = quality
    add_second_slot(p)
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1, 2))
    before = database_state(p.engine)
    reached = []
    targets = {
        "ledger": "UPDATE generation_attempts",
        "item": "INSERT INTO quiz_items",
        "claims": "INSERT INTO quiz_item_claims",
    }
    value = GenerationResult(
        items=tuple(validate_slot_item(s, generated_item(s.slot_no)) for s in p.plan.slots),
        failures=(),
        usage=None,
    )

    def writing(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(targets.get(phase, "never")):
            reached.append(True)
            raise RuntimeError("injected quality result failure")

    def wrote(conn, cursor, statement, parameters, context, executemany):
        if phase in {"lease", "date"} and statement.startswith("INSERT INTO quiz_item_claims"):
            reached.append(True)
            p.now += timedelta(seconds=61) if phase == "lease" else timedelta(days=1)

    def commit(connection):
        reached.append(True)
        raise RuntimeError("injected quality commit failure")

    original_quality = quiz_generation_service.filter_generation_quality

    def rejected(*args):
        original_quality(*args)
        reached.append(True)
        raise RuntimeError("injected quality filter failure")

    original_gate, gates = quiz_generation_service._check_current_knowledge, []

    def gate(*args):
        original_gate(*args)
        gates.append(True)
        if len(gates) == 2:
            reached.append(True)
            raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")

    event.listen(p.engine, "before_cursor_execute", writing)
    event.listen(p.engine, "after_cursor_execute", wrote)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    if phase == "quality":
        monkeypatch.setattr(quiz_generation_service, "filter_generation_quality", rejected)
    if phase == "gate":
        monkeypatch.setattr(quiz_generation_service, "_check_current_knowledge", gate)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            quiz_generation_service._finish(p.engine, p.claim, p.attempt_id, value)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", writing)
        event.remove(p.engine, "after_cursor_execute", wrote)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


def test_concurrent_results_share_committed_draft_fingerprints(quality):
    p = quality
    add_second_slot(p)
    first_request, first_attempt = p.request_id, p.attempt_id
    second_request, second_attempt = uuid4(), uuid4()
    quiz_generation_service._prepare(p.engine, p.claim, first_request, first_attempt, (1,))
    quiz_generation_service._prepare(p.engine, p.claim, second_request, second_attempt, (2,))
    values = [
        GenerationResult(
            items=(validate_slot_item(s, generated_item(s.slot_no)),), failures=(), usage=None
        )
        for s in p.plan.slots
    ]
    paused, released = Event(), Event()

    def pause(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO quiz_item_claims"):
            paused.set()
            assert released.wait(10)

    event.listen(p.engine, "after_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(
                quiz_generation_service._finish, p.engine, p.claim, first_attempt, values[0]
            )
            try:
                assert paused.wait(10)
                second = pool.submit(
                    quiz_generation_service._finish, p.engine, p.claim, second_attempt, values[1]
                )
                deadline, blocked = monotonic() + 5, False
                while monotonic() < deadline:
                    with p.engine.connect() as connection:
                        blocked = connection.scalar(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND wait_event_type='Lock')"
                            )
                        )
                    if blocked:
                        break
                    assert not second.done()
                    sleep(0.01)
                assert blocked and not second.done()
            finally:
                released.set()
            assert first.result(timeout=10).item_ids
            assert second.result(timeout=10).failed_slot_nos == (2,)
    finally:
        released.set()
        event.remove(p.engine, "after_cursor_execute", pause)
    after = database_state(p.engine)
    assert len(after["quiz_items"]) == 1
    assert [a["status"] for a in after["generation_attempts"]] == ["RESPONDED", "RESPONDED"]
