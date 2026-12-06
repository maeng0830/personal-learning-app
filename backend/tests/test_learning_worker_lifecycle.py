import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from personal_learning_app import main
from personal_learning_app.learning_worker import LearningWorker, complete_before_cancel


@pytest.mark.parametrize("fails", [False, True])
def test_cancellation_waits_for_inflight_thread_even_after_repeated_cancel(fails):
    started, released, finished = Event(), Event(), Event()

    def operation():
        started.set()
        assert released.wait(5)
        finished.set()
        if fails:
            raise RuntimeError("private-operation-error")
        return 42

    async def scenario():
        task = asyncio.create_task(complete_before_cancel(asyncio.to_thread(operation)))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and not finished.is_set()
        finally:
            released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(scenario())


def test_app_starts_worker_and_drains_it_before_disposing_pool(
    settings, frontend_dist, monkeypatch
):
    started, finished = Event(), Event()
    disposed = []

    class Worker:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, stop):
            started.set()
            await stop.wait()
            finished.set()

    monkeypatch.setattr(main, "LearningWorker", Worker)
    app = main.create_app(settings, frontend_dist)
    event.listen(
        app.state.database.engine,
        "engine_disposed",
        lambda engine: disposed.append(finished.is_set()),
    )
    with TestClient(app, base_url="http://localhost") as client:
        assert started.wait(5)
        assert client.get("/health/live").status_code == 200
        assert not finished.is_set() and not disposed
    assert finished.is_set() and disposed == [True]


def test_stopping_after_replay_prevents_starting_another_phase(settings, monkeypatch):
    worker = LearningWorker(SimpleNamespace(engine=None, readiness_code=lambda: None), settings)
    stop, phases = asyncio.Event(), []

    async def replay():
        phases.append("replay")
        stop.set()

    async def generation():
        pytest.fail("generation started after shutdown")

    monkeypatch.setattr(worker, "_replay", replay)
    monkeypatch.setattr(worker, "_generation", generation)
    asyncio.run(worker.run(stop))
    assert phases == ["replay"]


def test_production_scripted_permission_is_rejected_before_database_creation(
    settings, frontend_dist, monkeypatch
):
    def forbidden(*args):
        pytest.fail("database initialized")

    monkeypatch.setattr(main, "Database", forbidden)
    with pytest.raises(RuntimeError, match="SCRIPTED_EXECUTION_FORBIDDEN"):
        main.create_app(
            settings.model_copy(update={"app_env": "production"}),
            frontend_dist,
            scripted_generation_allowed=True,
        )


@pytest.mark.parametrize("reason", ["SCHEMA_NOT_READY", "DATABASE_UNAVAILABLE"])
def test_unready_database_does_not_claim_any_jobs(settings, monkeypatch, reason):
    worker = LearningWorker(SimpleNamespace(engine=None, readiness_code=lambda: reason), settings)

    async def forbidden():
        pytest.fail("job processing started before database readiness")

    monkeypatch.setattr(worker, "_replay", forbidden)
    monkeypatch.setattr(worker, "_generation", forbidden)
    assert asyncio.run(worker.run_once())
