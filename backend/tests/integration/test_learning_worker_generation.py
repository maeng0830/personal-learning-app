import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for
from test_quiz_generation_execution import ready as ready
from test_quiz_generation_finalization import add_second_slot
from test_quiz_generation_service import client
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import (
    learning_worker,
    quiz_generation_execution,
    quiz_generation_finalization,
    quiz_generation_requests,
    quiz_generation_retry,
    quiz_generation_service,
    quiz_item_storage,
    quiz_storage,
)
from personal_learning_app.learning_llm import LearningLlmError
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient, ScriptedStep
from personal_learning_app.learning_models import (
    DailySession,
    GenerationRequest,
    GenerationRequestSlot,
    LearningControl,
    QuizGenerationJob,
    QuizSlot,
)
from personal_learning_app.learning_worker import LearningWorker
from personal_learning_app.quiz_generation_execution import claim_generation
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def queued(ready, database_settings, monkeypatch):
    p = ready
    p.settings = database_settings
    p.database = SimpleNamespace(engine=p.engine, readiness_code=lambda: None)
    for module in (
        learning_worker,
        quiz_generation_execution,
        quiz_generation_finalization,
        quiz_generation_requests,
        quiz_generation_retry,
        quiz_generation_service,
        quiz_item_storage,
        quiz_storage,
    ):
        monkeypatch.setattr(module, "_now", lambda _: p.now)
    monkeypatch.setattr(quiz_generation_retry.random, "uniform", lambda a, b: 0.75)
    p.worker = LearningWorker(
        p.database, p.settings, learning_llm=ScriptedLearningLlmClient([]), budget_allowed=True
    )
    return p


def tick(p):
    return asyncio.run(p.worker.run_once())


def reply(p, *, items=None, error=None, slot_no=1):
    with Session(p.engine) as session:
        p.request_id = session.scalar(
            select(GenerationRequest.id)
            .join(GenerationRequestSlot, GenerationRequestSlot.request_id == GenerationRequest.id)
            .join(QuizSlot, QuizSlot.id == GenerationRequestSlot.slot_id)
            .where(GenerationRequest.job_id == p.job_id, QuizSlot.slot_no == slot_no)
            .order_by(GenerationRequestSlot.quality_round.desc())
            .limit(1)
        )
    llm = client(p, items=items, error=error)
    p.worker.learning_llm = llm
    return llm


def advance(p):
    with Session(p.engine) as session:
        p.now = max(p.now, session.get(QuizGenerationJob, p.job_id).next_run_at)


def test_worker_without_registered_jobs_does_not_create_anything(
    migrated_engine, database_settings
):
    before = database_state(migrated_engine)
    worker = LearningWorker(
        SimpleNamespace(engine=migrated_engine, readiness_code=lambda: None), database_settings
    )
    assert not asyncio.run(worker.run_once())
    assert database_state(migrated_engine) == before


def test_unconfigured_worker_does_not_claim_or_change_current_generation(queued):
    p = queued
    before = database_state(p.engine)
    p.worker = LearningWorker(p.database, p.settings)
    assert not tick(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_worker_registers_request_then_calls_and_finalizes_without_new_session(queued):
    p = queued
    assert not tick(p)
    scheduled = database_state(p.engine)
    assert scheduled["quiz_generation_jobs"][0]["status"] == "RETRY_WAIT"
    assert len(scheduled["generation_requests"]) == 1 and not scheduled["generation_attempts"]
    llm = reply(p)
    assert not tick(p)
    after = database_state(p.engine)
    assert after["daily_sessions"][0]["generation_status"] == "READY"
    assert len(after["daily_sessions"]) == len(after["quiz_generation_jobs"]) == 1
    assert len(after["generation_attempts"]) == len(after["quiz_items"]) == len(llm.calls) == 1
    assert not tick(p) and database_state(p.engine) == after


def test_worker_quality_retries_only_failed_slot_then_publishes_partial(queued):
    p = queued
    add_second_slot(p)
    tick(p)
    reply(p, items=[generated_item(), generated_item(2)])
    assert not tick(p)
    original = database_state(p.engine)
    for _ in range(2):
        reply(p, slot_no=2, items=[generated_item(2)])
        assert not tick(p)
    after = database_state(p.engine)
    assert after["daily_sessions"][0]["generation_status"] == "PARTIAL"
    assert after["quiz_items"] == original["quiz_items"]
    assert after["quiz_item_claims"] == original["quiz_item_claims"]
    assert len(after["generation_requests"]) == len(after["generation_attempts"]) == 3
    assert all(a["attempt_no"] == 1 for a in after["generation_attempts"])


def test_worker_respects_persisted_transport_retry_after_restart(queued):
    p = queued
    tick(p)
    reply(p, error=LearningLlmError("RATE_LIMITED", retry_after_seconds=20))
    tick(p)
    before = database_state(p.engine)
    old_request = p.request_id
    llm = reply(p)
    p.worker = LearningWorker(p.database, p.settings, learning_llm=llm, budget_allowed=True)
    assert not tick(p) and not llm.calls and database_state(p.engine) == before
    advance(p)
    assert not tick(p)
    after = database_state(p.engine)
    assert len(after["generation_requests"]) == 1 and llm.calls == (
        ("QUIZ_GENERATION", old_request),
    )
    assert sorted(a["attempt_no"] for a in after["generation_attempts"]) == [1, 2]
    assert after["daily_sessions"][0]["generation_status"] == "READY"


def test_worker_preserves_started_on_unexpected_error_and_reuses_same_request(queued, monkeypatch):
    p = queued
    tick(p)
    llm = reply(p)

    async def failed(request):
        raise RuntimeError("private-call-failure")

    monkeypatch.setattr(llm, "generate_quiz", failed)
    assert tick(p)
    before = database_state(p.engine)
    assert before["generation_attempts"][0]["status"] == "STARTED"
    reply(p)
    advance(p)
    assert not tick(p)
    after = database_state(p.engine)
    assert before["generation_attempts"][0] in after["generation_attempts"]
    assert len(after["generation_requests"]) == 1
    assert after["daily_sessions"][0]["generation_status"] == "READY"


def test_worker_reclaims_expired_started_and_rejects_old_result(queued):
    p = queued
    with Session(p.engine) as session, session.begin():
        old = claim_generation(session, p.job_id)
    from uuid import uuid4

    request_id, attempt_id = uuid4(), uuid4()
    quiz_generation_service._prepare(p.engine, old, request_id, attempt_id, (1,))
    before = database_state(p.engine)
    p.now += timedelta(seconds=61)
    llm = reply(p)
    assert not tick(p) and len(llm.calls) == 1
    after = database_state(p.engine)
    assert before["generation_attempts"][0] in after["generation_attempts"]
    with pytest.raises(QuizStorageError):
        quiz_generation_service._finish(p.engine, old, attempt_id, LearningLlmError("TIMEOUT"))
    assert database_state(p.engine) == after


@pytest.mark.parametrize("budget_blocked", [False, True])
def test_worker_expires_previous_day_without_client_or_erasing_input(queued, budget_blocked):
    p = queued
    if budget_blocked:
        with p.engine.begin() as connection:
            connection.execute(
                update(QuizGenerationJob).values(
                    status="BLOCKED_BY_BUDGET", next_run_at=p.now + timedelta(days=5)
                )
            )
            connection.execute(update(DailySession).values(generation_status="BLOCKED_BY_BUDGET"))
    before = database_state(p.engine)
    p.now += timedelta(days=1)
    p.worker = LearningWorker(p.database, p.settings)
    assert not tick(p)
    after = database_state(p.engine)
    assert after["daily_sessions"][0]["generation_status"] == "EXPIRED"
    assert (
        after["quiz_generation_jobs"][0]["input_snapshot"]
        == before["quiz_generation_jobs"][0]["input_snapshot"]
    )
    for key in ("quiz_slots", "generation_requests", "generation_attempts", "quiz_items"):
        assert after[key] == before[key]


def test_restore_and_fresh_full_do_not_resume_worker_jobs(queued):
    p = queued
    tick(p)
    prepare_restore(p.engine)
    apply(p.engine, document_for(revision=43))
    before = database_state(p.engine)
    assert not tick(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("model", [LearningControl, DailySession, QuizGenerationJob])
def test_dispatcher_skips_locked_control_session_or_job(queued, model):
    p = queued
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        session.scalars(select(model).with_for_update()).all()
        with ThreadPoolExecutor(1) as pool:
            assert (
                pool.submit(learning_worker._claim_generation, p.engine, True).result(timeout=3)
                is None
            )
    assert database_state(p.engine) == before


@pytest.mark.parametrize("phase", ["job", "session", "commit"])
def test_dispatcher_claim_rolls_back_every_write(queued, phase):
    p = queued
    before, reached = database_state(p.engine), []

    def writing(conn, cursor, statement, parameters, context, executemany):
        target = "UPDATE quiz_generation_jobs" if phase == "job" else "UPDATE daily_sessions"
        if phase != "commit" and statement.startswith(target):
            reached.append(True)
            raise RuntimeError("claim write failure")

    def commit(conn):
        reached.append(True)
        raise RuntimeError("claim commit failure")

    event.listen(p.engine, "before_cursor_execute", writing)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    try:
        with pytest.raises(RuntimeError):
            learning_worker._claim_generation(p.engine, True)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", writing)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


def test_two_workers_call_same_request_only_once(queued):
    p = queued
    tick(p)
    llm = reply(p)

    async def scenario():
        released = asyncio.Event()
        p.worker.learning_llm = ScriptedLearningLlmClient(
            [
                ScriptedStep(
                    p.request_id,
                    "QUIZ_GENERATION",
                    json.dumps({"schema_version": 1, "items": [p.output]}).encode(),
                    release=released,
                )
            ]
        )
        first = asyncio.create_task(p.worker.run_once())
        try:

            async def called():
                while not p.worker.learning_llm.calls:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(called(), 5)
            second = LearningWorker(
                p.database, p.settings, learning_llm=p.worker.learning_llm, budget_allowed=True
            )
            assert not await second.run_once()
        finally:
            released.set()
        assert not await first

    asyncio.run(scenario())
    after = database_state(p.engine)
    assert not llm.calls
    assert len(p.worker.learning_llm.calls) == len(after["generation_attempts"]) == 1
    assert after["daily_sessions"][0]["generation_status"] == "READY"
