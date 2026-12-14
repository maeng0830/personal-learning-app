from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx2
import pytest
from knowledge_helpers import assert_error
from learning_llm_helpers import generation_request, slot
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_quiz_today_api import GENERATE
from test_quiz_today_api import available as available

from personal_learning_app import openai_request
from personal_learning_app.learning_models import LlmPolicy
from personal_learning_app.openai_request import OpenAIPolicy, freeze_call

pytestmark = pytest.mark.integration
PATH = "/api/v1/llm/policies"
GENERATION = "QUIZ_GENERATION"
GRADING = "SUBJECTIVE_GRADING"
QUIZ = PATH + "/" + GENERATION
GRADE = PATH + "/" + GRADING
KEY = "sk-fake-settings-only"
LUNA = "gpt-6-luna"
SOL = "gpt-6.2-sol"
BODY = dict(
    provider="OPENAI", model=LUNA, max_output_tokens=8192, timeout_seconds=60, expected_version=0
)


@pytest.fixture(autouse=True)
def server_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setattr(
        httpx2.AsyncClient, "send", lambda *args, **kwargs: pytest.fail("External call")
    )


def test_admin_only(knowledge_client):
    assert_error(knowledge_client.get(PATH), 401, "AUTH_REQUIRED")
    assert_error(knowledge_client.put(QUIZ, json=BODY), 401, "AUTH_REQUIRED")
    headers = {"Authorization": "Bearer test-import-only"}
    assert_error(knowledge_client.get(PATH, headers=headers), 403, "SCOPE_FORBIDDEN")
    assert_error(knowledge_client.put(QUIZ, headers=headers, json=BODY), 403, "SCOPE_FORBIDDEN")


def test_save_requires_origin_and_csrf(signed_in, migrated_engine):
    before = database_state(migrated_engine)
    for header, error in (("Origin", "ORIGIN_REJECTED"), ("X-CSRF-Token", "CSRF_REJECTED")):
        original = signed_in.headers.pop(header)
        assert_error(signed_in.put(QUIZ, json=BODY), 403, error)
        assert_error(signed_in.put(QUIZ, json=BODY, headers={header: "bad"}), 403, error)
        signed_in.headers[header] = original
    assert database_state(migrated_engine) == before


def test_independent_policies_and_fixed_request_never_enable_paid_jobs(signed_in, migrated_engine):
    before = database_state(migrated_engine)
    assert before["llm_policies"] == []
    initial = signed_in.get(PATH)
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json() == {
        "key_available": True,
        "models": [LUNA, SOL],
        "policies": {
            purpose: {"version": 0, "status": "UNSET"} for purpose in (GENERATION, GRADING)
        },
    }
    assert database_state(migrated_engine) == before
    assert_error(
        signed_in.put(QUIZ, json=BODY | {"expected_version": 1}), 409, "CONFIGURATION_CONFLICT"
    )
    result = signed_in.put(QUIZ, json=BODY)
    assert result.status_code == 200 and KEY not in result.text
    assert result.headers["cache-control"] == "no-store"
    assert signed_in.get(PATH).json()["policies"][GRADING]["status"] == "UNSET"

    def snapshot():
        with Session(migrated_engine) as session:
            row = session.get(LlmPolicy, GENERATION)
            policy = OpenAIPolicy.model_validate(row, from_attributes=True)
        return freeze_call(policy, request, input_token_bound=10000)

    request = generation_request(slot()).model_copy(update={"prompt_version": "quiz-generation-v1"})
    frozen = snapshot()
    for grading in (False, True):
        if grading:
            saved = signed_in.put(GRADE, json=BODY | {"max_output_tokens": 4096})
            assert saved.status_code == 200
        today = "/api/v1/quiz/today"
        assert signed_in.get(today).json()["reason"] == "NOT_CONFIGURED"
        assert_error(signed_in.post(today + "/generate", json={}), 409, "NOT_CONFIGURED")
    changed = signed_in.put(QUIZ, json=BODY | {"expected_version": 1, "model": SOL})
    assert changed.status_code == 200
    current = signed_in.get(PATH)
    assert KEY not in current.text
    assert current.json()["policies"] == {GENERATION: changed.json(), GRADING: saved.json()}
    assert (frozen.policy.version, frozen.policy.model) == (1, LUNA)
    assert freeze_call(frozen.policy, request, input_token_bound=10000) == frozen
    new = snapshot()
    assert (new.policy.version, new.policy.model) == (2, SOL)
    assert new.body_hash != frozen.body_hash
    after = database_state(migrated_engine)
    assert KEY not in str(after)
    assert len(after.pop("llm_policies")) == 2
    before.pop("llm_policies")
    assert after == before


def test_policy_change_keeps_pending_scripted_job(available, migrated_engine):
    job = available.post(GENERATE, json={})
    assert job.status_code == 202
    before = database_state(migrated_engine)
    assert available.put(QUIZ, json=BODY).status_code == 200
    assert available.put(GRADE, json=BODY).status_code == 200
    assert available.put(QUIZ, json=BODY | {"model": SOL, "expected_version": 1}).status_code == 200
    assert available.post(GENERATE, json={}).json() == job.json()
    after = database_state(migrated_engine)
    after.pop("llm_policies")
    before.pop("llm_policies")
    assert after == before
    assert not available.app.state.learning_llm.calls


def test_invalid_settings_and_unknown_purpose_preserve_saved_policy(signed_in):
    assert signed_in.put(QUIZ, json=BODY).status_code == 200
    before = signed_in.get(PATH).json()
    valid = BODY | {"expected_version": 1}
    assert_error(signed_in.get(PATH + "?extra=1"), 422, "INVALID_INPUT")
    assert_error(signed_in.put(QUIZ + "?extra=1", json=valid), 422, "INVALID_INPUT")
    for change in (
        {"provider": "SCRIPTED"},
        {"model": "other"},
        {"model": None},
        {"api_key": KEY},
        {"timeout_seconds": 0},
        {"timeout_seconds": 2**31},
        {"max_output_tokens": 15},
        {"max_output_tokens": 128001},
        {"max_output_tokens": "4096"},
        {"version": 2},
        {"expected_version": True},
        {"expected_version": -1},
        {"expected_version": 2**31 - 1},
    ):
        response = signed_in.put(QUIZ, json=valid | change)
        assert_error(response, 422, "INVALID_INPUT")
        assert KEY not in response.text
    for field in valid:
        assert_error(
            signed_in.put(QUIZ, json={k: v for k, v in valid.items() if k != field}),
            422,
            "INVALID_INPUT",
        )
    assert_error(signed_in.put(PATH + "/OTHER", json=BODY), 422, "INVALID_INPUT")
    assert signed_in.get(PATH).json() == before


def test_unavailable_key_price_and_unsupported_saved_model(signed_in, migrated_engine, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY")
    assert signed_in.get(PATH).json()["key_available"] is False
    assert_error(signed_in.put(QUIZ, json=BODY), 409, "KEY_UNAVAILABLE")
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    assert signed_in.put(QUIZ, json=BODY).status_code == 200
    before = database_state(migrated_engine)
    monkeypatch.setenv("OPENAI_API_KEY", "invalid key")
    data = signed_in.get(PATH).json()
    assert not data["key_available"]
    assert data["policies"][GENERATION]["status"] == "KEY_UNAVAILABLE"
    assert_error(signed_in.put(QUIZ, json=BODY | {"expected_version": 1}), 409, "KEY_UNAVAILABLE")
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setattr(openai_request, "PRICES", {SOL: openai_request.PRICES[SOL]})
    data = signed_in.get(PATH).json()
    assert data["models"] == [SOL]
    assert data["policies"][GENERATION]["status"] == "PRICE_UNAVAILABLE"
    assert_error(signed_in.put(QUIZ, json=BODY | {"expected_version": 1}), 409, "PRICE_UNAVAILABLE")
    assert database_state(migrated_engine) == before
    with migrated_engine.begin() as connection:
        connection.execute(update(LlmPolicy).values(model="retired-model"))
    assert signed_in.get(PATH).json()["policies"][GENERATION] == {
        "version": 1,
        "status": "UNSUPPORTED",
    }
    repaired = signed_in.put(QUIZ, json=BODY | {"expected_version": 1, "model": SOL})
    assert repaired.json()["version"] == 2 and repaired.json()["status"] == "CONFIGURED"


def test_only_one_concurrent_registration_or_change_wins(signed_in, migrated_engine):
    barrier = Barrier(2)

    def save(model, expected):
        barrier.wait(timeout=5)
        return signed_in.put(QUIZ, json=BODY | {"model": model, "expected_version": expected})

    with ThreadPoolExecutor(max_workers=2) as executor:
        for expected in (0, 1):
            futures = [executor.submit(save, model, expected) for model in (LUNA, SOL)]
            winner, loser = sorted(
                [future.result(timeout=10) for future in futures], key=lambda r: r.status_code
            )
            assert winner.status_code == 200
            assert_error(loser, 409, "CONFIGURATION_CONFLICT")
            with Session(migrated_engine) as session:
                row = session.scalars(select(LlmPolicy)).one()
                assert (row.version, row.model) == (expected + 1, winner.json()["model"])


MODELS = "/api/v1/llm/models"
SYNC = MODELS + "/sync"


def test_catalog_authentication_and_gate(signed_in, monkeypatch):
    monkeypatch.delenv("OPENAI_EXECUTION_APPROVAL", raising=False)
    assert not signed_in.get(MODELS).json()["sync_enabled"]
    assert_error(signed_in.post(SYNC, json={}), 409, "NOT_CONFIGURED")
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", "count-cost-risk-data-and-paid-approved")
    assert_error(signed_in.post(SYNC, json={}, headers={"Origin": "bad"}), 403, "ORIGIN_REJECTED")
    assert_error(
        signed_in.post(SYNC, json={}, headers={"X-CSRF-Token": "bad"}), 403, "CSRF_REJECTED"
    )
    assert_error(signed_in.post(SYNC, json={"key": "no"}), 422, "INVALID_INPUT")
    signed_in.cookies.clear()
    assert signed_in.get(MODELS).status_code == 401
    assert signed_in.post(SYNC, json={}).status_code == 401


def test_catalog_failure_retirement_and_key_change(signed_in, migrated_engine, monkeypatch):
    from personal_learning_app.api import llm

    results = iter(
        [
            (None, "ACCESS_DENIED"),
            ({LUNA: "2020-01-01", SOL: None, "unverified": None}, None),
            (None, "INVALID_RESPONSE"),
            ({"new-model": None}, None),
        ]
    )

    async def fetch(key):
        assert key == KEY
        return next(results)

    monkeypatch.setattr(llm, "list_models", fetch)
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", "count-cost-risk-data-and-paid-approved")
    c = signed_in
    assert c.put(QUIZ, json=BODY).status_code == 200
    initial = c.get(PATH).json()
    assert c.post(SYNC, json={}).json()["last_error"] == "ACCESS_DENIED"
    assert c.get(PATH).json() == initial
    saved = c.post(SYNC, json={}).json()
    assert saved["synced_at"] and not saved["last_error"]
    assert [m["status"] for m in saved["models"]] == ["RETIRED", "SELECTABLE", "UNVERIFIED"]
    assert c.get(PATH).json()["models"] == [SOL]
    assert_error(c.put(GRADE, json=BODY), 409, "MODEL_UNAVAILABLE")
    assert c.put(GRADE, json=BODY | {"model": "unverified"}).status_code == 422
    assert c.post(SYNC, json={}).json() == saved | {"last_error": "INVALID_RESPONSE"}
    assert c.get(MODELS).json() == saved | {"last_error": "INVALID_RESPONSE"}
    assert c.post(SYNC, json={}).json()["models"][1]["status"] == "CHECK_ACCESS"
    assert c.get(PATH).json()["policies"] == initial["policies"]
    assert KEY not in str(database_state(migrated_engine))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-other-test-project")
    assert c.get(MODELS).json()["synced_at"] is None
    assert c.get(PATH).json() == initial


def test_sync_excludes_another_refresh_and_policy_save(signed_in, monkeypatch):
    from personal_learning_app.api import llm

    barrier = Barrier(2, timeout=10)

    async def fetch(key):
        barrier.wait()
        barrier.wait()
        return {SOL: None}, None

    monkeypatch.setattr(llm, "list_models", fetch)
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", "count-cost-risk-data-and-paid-approved")
    with ThreadPoolExecutor(max_workers=1) as pool:
        sync = pool.submit(signed_in.post, SYNC, json={})
        barrier.wait()
        assert_error(signed_in.post(SYNC, json={}), 409, "SYNC_BUSY")
        assert_error(signed_in.put(QUIZ, json=BODY), 409, "SYNC_BUSY")
        barrier.wait()
        assert sync.result(timeout=10).status_code == 200
    assert_error(signed_in.put(QUIZ, json=BODY), 409, "MODEL_UNAVAILABLE")
