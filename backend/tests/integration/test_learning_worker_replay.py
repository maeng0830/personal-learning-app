import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for
from test_learning_replay_execution import ready as ready
from test_learning_replay_storage import exclude

from personal_learning_app import (
    learning_replay_input,
    learning_replay_publication,
    learning_replay_storage,
    learning_worker,
)
from personal_learning_app.learning_models import LearningControl, LearningReplayJob
from personal_learning_app.learning_worker import LearningWorker
from personal_learning_app.main import create_app
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def replaying(ready, database_settings, monkeypatch):
    p = ready
    p.settings = database_settings
    p.database = SimpleNamespace(engine=p.engine, readiness_code=lambda: None)
    for module in (
        learning_worker,
        learning_replay_input,
        learning_replay_publication,
        learning_replay_storage,
    ):
        monkeypatch.setattr(module, "_now", lambda _: p.now)
    p.worker = LearningWorker(p.database, p.settings)
    return p


def tick(p):
    return asyncio.run(p.worker.run_once())


def test_worker_publishes_replay_without_erasing_history_or_calling_llm(replaying):
    p = replaying
    before = database_state(p.engine)
    assert not tick(p)
    after = database_state(p.engine)
    assert after["learning_replay_jobs"][0]["status"] == "SUCCEEDED"
    assert after["learning_unit_states"][0]["effective_answer_count"] == 1
    assert after["learning_control"][0]["published_source_version"] == 1
    for key in ("responses", "grading_outcomes", "learning_events", "quiz_generation_jobs"):
        assert after[key] == before[key]
    assert not tick(p) and database_state(p.engine) == after


def test_changed_source_is_deferred_and_rebuilt_from_latest_input(replaying, monkeypatch):
    p = replaying
    original = learning_worker.calculate_learning_replay

    def changed(*args):
        result = original(*args)
        exclude(p)
        return result

    monkeypatch.setattr(learning_worker, "calculate_learning_replay", changed)
    assert tick(p)
    before = database_state(p.engine)
    assert before["learning_replay_jobs"][0]["status"] == "RETRY_WAIT"
    assert before["learning_replay_jobs"][0]["next_run_at"] >= p.now + timedelta(seconds=5)
    assert not tick(p) and database_state(p.engine) == before
    monkeypatch.setattr(learning_worker, "calculate_learning_replay", original)
    p.now += timedelta(seconds=5)
    p.worker = LearningWorker(p.database, p.settings)
    assert not tick(p)
    after = database_state(p.engine)
    assert after["learning_control"][0]["published_source_version"] == 2
    assert after["learning_unit_states"] == after["recipe_states"] == []
    assert after["responses"] == before["responses"]


@pytest.mark.parametrize("change", ["study", "withdrawn"])
def test_current_knowledge_holds_uncertain_context_and_replays_permanent_exclusion(
    replaying, change
):
    p = replaying
    document = document_for(revision=43)
    document["claims"][0]["verification"].update(
        revision=2,
        status="CONTRADICTED" if change == "withdrawn" else "VERIFIED",
        record_id="verification:demo:ready-only:2",
    )
    if change == "study":
        document["claims"][0]["study"]["quiz_eligible"] = False
    apply(p.engine, document)
    before = database_state(p.engine)
    assert tick(p) == (change == "study")
    after = database_state(p.engine)
    assert after["learning_replay_jobs"][0]["status"] == (
        "RETRY_WAIT" if change == "study" else "SUCCEEDED"
    )
    for key in (
        "learning_unit_states",
        "recipe_states",
        "responses",
        "grading_outcomes",
        "learning_events",
    ):
        assert after[key] == before[key]
    verified = document_for(revision=44)
    verified["claims"][0]["verification"].update(
        revision=3, status="VERIFIED", record_id="verification:demo:ready-only:3"
    )
    apply(p.engine, verified)
    p.now += timedelta(seconds=5)
    assert not tick(p)
    final = database_state(p.engine)
    assert final["learning_replay_jobs"][0]["status"] == "SUCCEEDED"
    assert final["learning_control"][0]["published_source_version"] == (
        1 if change == "study" else 3
    )
    if change == "withdrawn":
        assert final["learning_unit_states"] == final["recipe_states"] == []
        assert final["learning_events"] == before["learning_events"]


def test_worker_renews_lease_during_connection_free_calculation(replaying, monkeypatch):
    p = replaying
    original = learning_worker.calculate_learning_replay
    renew = learning_worker._renew_replay
    released, renewed = Event(), Event()
    times = []

    def calculate(*args):
        result = original(*args)
        assert p.engine.pool.checkedout() == 0
        assert released.wait(5)
        return result

    def heartbeat(*args):
        p.now += timedelta(seconds=30)
        renew(*args)
        times.append(p.now)
        if len(times) == 2:
            renewed.set()

    monkeypatch.setattr(learning_worker, "calculate_learning_replay", calculate)
    monkeypatch.setattr(learning_worker, "_renew_replay", heartbeat)
    monkeypatch.setattr(learning_worker, "REPLAY_HEARTBEAT_SECONDS", 0.1)

    async def scenario():
        task = asyncio.create_task(p.worker.run_once())
        try:
            assert await asyncio.to_thread(renewed.wait, 5)
        finally:
            released.set()
        assert not await task

    asyncio.run(scenario())
    assert len(times) >= 2
    assert database_state(p.engine)["learning_replay_jobs"][0]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("restore", [False, True])
def test_second_worker_and_restore_cannot_take_live_replay_result(replaying, monkeypatch, restore):
    p = replaying
    original = learning_worker.calculate_learning_replay
    started, released = Event(), Event()

    def calculate(*args):
        result = original(*args)
        started.set()
        assert released.wait(5)
        return result

    monkeypatch.setattr(learning_worker, "calculate_learning_replay", calculate)

    async def scenario():
        first = asyncio.create_task(p.worker.run_once())
        before = None
        try:
            assert await asyncio.to_thread(started.wait, 5)
            if restore:
                prepare_restore(p.engine)
                before = database_state(p.engine)
            second = LearningWorker(p.database, p.settings)
            assert not await second.run_once()
        finally:
            released.set()
        assert await first is restore
        if restore:
            assert database_state(p.engine) == before

    asyncio.run(scenario())
    assert database_state(p.engine)["learning_replay_jobs"][0]["status"] == (
        "BLOCKED_BY_RECOVERY" if restore else "SUCCEEDED"
    )


@pytest.mark.parametrize("model", [LearningControl, LearningReplayJob])
def test_replay_dispatcher_skips_locked_rows(replaying, model):
    p = replaying
    before = database_state(p.engine)
    with Session(p.engine) as session, session.begin():
        session.scalars(select(model).with_for_update()).all()
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(learning_worker._claim_replay, p.engine).result(timeout=3) is None
    assert database_state(p.engine) == before


def test_app_lifespan_processes_existing_replay_and_stops_cleanly(replaying, frontend_dist):
    p = replaying
    before = database_state(p.engine)
    app = create_app(p.settings, frontend_dist)
    with TestClient(app, base_url=p.settings.app_origin) as browser:
        deadline = monotonic() + 5
        while database_state(p.engine)["learning_replay_jobs"][0]["status"] != "SUCCEEDED":
            assert monotonic() < deadline
            sleep(0.02)
        assert browser.get("/health/ready").status_code == 200
        response = browser.get("/api/v1/quiz/today")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "AUTH_REQUIRED"
    after = database_state(p.engine)
    assert len(after["learning_replay_jobs"]) == 1
    assert len(after["quiz_generation_jobs"]) == len(before["quiz_generation_jobs"])
    assert len(after["daily_sessions"]) == len(before["daily_sessions"])
