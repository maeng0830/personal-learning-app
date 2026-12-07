import asyncio
from uuid import UUID

import pytest
from learning_llm_helpers import (
    generated_item,
    generation_request,
    generation_response,
    grading_request,
    grading_response,
)

from personal_learning_app.learning_llm import LearningLlmClient, LearningLlmError
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient, ScriptedStep
from personal_learning_app.main import create_app
from personal_learning_app.settings import Settings


def test_both_operations_use_only_explicit_script_and_exhaust_without_fallback():
    async def scenario():
        generation = generation_request()
        grading = grading_request()
        client = ScriptedLearningLlmClient(
            [
                ScriptedStep(
                    generation.request_id,
                    generation.purpose,
                    response=generation_response(generated_item()),
                ),
                ScriptedStep(grading.request_id, grading.purpose, response=grading_response()),
            ]
        )
        assert isinstance(client, LearningLlmClient)
        assert (await client.generate_quiz(generation)).items[0].slot_no == 1
        assert (await client.grade_subjective(grading)).output.score == 2
        assert client.calls == (
            (generation.purpose, generation.request_id),
            (grading.purpose, grading.request_id),
        )
        with pytest.raises(LearningLlmError, match="SCRIPT_EXHAUSTED"):
            await client.generate_quiz(generation)
        assert len(client.calls) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "code",
    [
        "TRANSIENT_ERROR",
        "RATE_LIMITED",
        "TIMEOUT",
        "BUDGET_UNAVAILABLE",
        "NOT_CONFIGURED",
        "PERMANENT_ERROR",
    ],
)
def test_normalized_failures_do_not_retry_or_consume_next_step(code):
    async def scenario():
        request = generation_request()
        failure = LearningLlmError(code, retry_after_seconds=4)
        client = ScriptedLearningLlmClient(
            [
                ScriptedStep(request.request_id, request.purpose, error=failure),
                ScriptedStep(
                    request.request_id,
                    request.purpose,
                    response=generation_response(generated_item()),
                ),
            ]
        )
        with pytest.raises(LearningLlmError) as caught:
            await client.generate_quiz(request)
        assert caught.value is failure
        assert caught.value.retry_after_seconds == 4
        assert len(client.calls) == 1
        assert (await client.generate_quiz(request)).items
        assert len(client.calls) == 2

    asyncio.run(scenario())


def test_quality_failure_and_uncertainty_are_explicit_scenarios():
    async def scenario():
        request = generation_request()
        grading = grading_request()
        bad_item = generated_item()
        bad_item["correct_choice_id"] = "not-provided"
        client = ScriptedLearningLlmClient(
            [
                ScriptedStep(
                    request.request_id, request.purpose, response=generation_response(bad_item)
                ),
                ScriptedStep(
                    grading.request_id, grading.purpose, response=grading_response(uncertain=True)
                ),
            ]
        )
        assert (await client.generate_quiz(request)).failures[0].code == "INVALID_ITEM"
        assert (await client.grade_subjective(grading)).output.score is None
        assert len(client.calls) == 2

    asyncio.run(scenario())


def test_delay_waits_for_release_and_cancellation_does_not_restore_started_step():
    async def scenario():
        request = generation_request()
        release = asyncio.Event()
        client = ScriptedLearningLlmClient(
            [
                ScriptedStep(
                    request.request_id,
                    request.purpose,
                    response=generation_response(generated_item()),
                    release=release,
                ),
            ]
        )
        pending = asyncio.create_task(client.generate_quiz(request))
        await asyncio.sleep(0)
        assert not pending.done()
        assert len(client.calls) == 1
        release.set()
        assert (await pending).items

        release = asyncio.Event()
        client = ScriptedLearningLlmClient(
            [
                ScriptedStep(
                    request.request_id,
                    request.purpose,
                    response=generation_response(generated_item()),
                    release=release,
                ),
            ]
        )
        pending = asyncio.create_task(client.generate_quiz(request))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with pytest.raises(LearningLlmError, match="SCRIPT_EXHAUSTED"):
            await client.generate_quiz(request)
        assert len(client.calls) == 1

    asyncio.run(scenario())


def test_unexpected_request_does_not_consume_script_or_record_private_input():
    async def scenario():
        request = generation_request()
        client = ScriptedLearningLlmClient(
            [
                ScriptedStep(
                    request.request_id,
                    request.purpose,
                    response=generation_response(generated_item()),
                ),
            ]
        )
        other = generation_request(request_id=UUID(int=9))
        with pytest.raises(LearningLlmError, match="UNEXPECTED_REQUEST"):
            await client.generate_quiz(other)
        assert client.calls == ()
        await client.generate_quiz(request)
        assert "개발용" not in repr(client.calls)
        assert "question" not in repr(client.calls)

    asyncio.run(scenario())


@pytest.mark.parametrize("environment", ["development", "test", "production"])
def test_environment_alone_does_not_create_a_fake(
    settings, frontend_dist, environment, monkeypatch
):
    monkeypatch.setenv("LEARNING_LLM_PROVIDER", "fake")
    configured = Settings(**(settings.model_dump() | {"app_env": environment}))
    app = create_app(configured, frontend_dist)
    assert app.state.learning_llm is None
    app.state.database.engine.dispose()


@pytest.mark.parametrize("environment", ["development", "test"])
def test_explicit_injection_is_idle_during_startup_and_reads(settings, frontend_dist, environment):
    from fastapi.testclient import TestClient

    client = ScriptedLearningLlmClient([])
    configured = Settings(**(settings.model_dump() | {"app_env": environment}))
    app = create_app(configured, frontend_dist, learning_llm=client)
    assert app.state.learning_llm is client
    with TestClient(app, base_url="http://localhost") as browser:
        assert browser.get("/health/live").status_code == 200
        assert browser.get("/").status_code == 200
        response = browser.get("/api/v1/quiz/today")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert client.calls == ()


def test_production_rejects_any_injected_client_before_database_creation(
    settings, frontend_dist, monkeypatch
):
    client = ScriptedLearningLlmClient([])
    client.is_fake = False
    configured = Settings(**(settings.model_dump() | {"app_env": "production"}))

    def unexpected_database(*args, **kwargs):
        raise AssertionError("Database must not be initialized")

    monkeypatch.setattr("personal_learning_app.main.Database", unexpected_database)
    with pytest.raises(RuntimeError, match="restricted to development and test"):
        create_app(configured, frontend_dist, learning_llm=client)


def test_invalid_injected_client_is_rejected(settings, frontend_dist):
    with pytest.raises(TypeError, match="LearningLlmClient"):
        create_app(settings, frontend_dist, learning_llm=object())


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"response": b"{}", "error": LearningLlmError("TIMEOUT")},
        {"response": "{}"},
        {"error": RuntimeError("private-marker")},
        {"response": b"{}", "usage": 0},
        {"response": b"{}", "release": True},
    ],
)
def test_step_requires_explicit_validated_outcome(changes):
    with pytest.raises(ValueError):
        ScriptedStep(UUID(int=1), "QUIZ_GENERATION", **changes)


@pytest.mark.parametrize("retry_after", [True, -1, "4", 2**31])
def test_failure_metadata_is_bounded_without_coercion(retry_after):
    with pytest.raises(ValueError):
        LearningLlmError("TIMEOUT", retry_after_seconds=retry_after)
