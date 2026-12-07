import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from knowledge_helpers import assert_error
from learning_llm_helpers import generated_item, generation_response
from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for, register

from personal_learning_app import quiz, quiz_today
from personal_learning_app.api import quiz as api
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient, ScriptedStep
from personal_learning_app.learning_models import (
    DailySession,
    GenerationRecipe,
    GenerationRequest,
    LearningControl,
    LearningUnit,
    QuizGenerationJob,
)
from personal_learning_app.learning_worker import LearningWorker
from personal_learning_app.quiz import GenerationPlan, session_window
from personal_learning_app.quiz_storage import QuizStorageError

pytestmark = pytest.mark.integration
TODAY = "/api/v1/quiz/today"
GENERATE = TODAY + "/generate"


@pytest.fixture
def available(signed_in, migrated_engine):
    register(migrated_engine)
    value = document_for()
    value["concepts"][0]["learning_objectives"] = [
        "RECALL",
        "UNDERSTAND",
        "COMPARE",
        "APPLY",
        "ANALYZE",
    ]
    apply(migrated_engine, value)
    signed_in.app.state.learning_llm = ScriptedLearningLlmClient([])
    signed_in.app.state.scripted_generation_allowed = True
    return signed_in


def test_empty_get_and_not_configured_post_never_create_state(signed_in, migrated_engine):
    before = database_state(migrated_engine)
    for _ in range(2):
        response = signed_in.get(TODAY)
        assert response.status_code == 200
        assert response.json()["session"] is None
        assert response.json()["generation_action"] == "NONE"
        assert response.json()["reason"] == "NOT_CONFIGURED"
        assert response.headers["cache-control"] == "no-store"
    assert_error(signed_in.post(GENERATE, json={}), 409, "NOT_CONFIGURED")
    assert database_state(migrated_engine) == before


def test_start_get_is_read_only_and_post_reuses_fixed_plan(available, migrated_engine):
    client = available
    before = database_state(migrated_engine)
    assert client.get(TODAY).json()["generation_action"] == "START"
    assert database_state(migrated_engine) == before
    first = client.post(GENERATE, json={})
    assert first.status_code == 202, first.text
    data = first.json()
    assert data["session"]["planned_count"] == 4
    assert data["session"]["published_count"] == 0
    with Session(migrated_engine) as session:
        job = session.get(QuizGenerationJob, UUID(data["job"]["id"]))
        plan = GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
        assert len(plan.selection.candidates) == 5
        assert len({s.unit for s in plan.slots}) == 4
        assert [s.recipe.format for s in plan.slots] == ["MCQ"] * 3 + ["SUBJECTIVE"]
        assert [c.role for c in plan.selection.choices] == [
            "REVIEW",
            "STANDARD",
            "CHALLENGE",
            "SUBJECTIVE",
        ]
        assert session.scalar(select(func.count()).select_from(LearningUnit)) == 0
        assert session.scalar(select(func.count()).select_from(GenerationRecipe)) == 0
    after = database_state(migrated_engine)
    for _ in range(2):
        assert client.get(TODAY).json()["generation_action"] == "NONE"
        assert client.post(GENERATE, json={}).json() == data
    draft = client.get("/api/v1/quiz/sessions/" + data["session"]["id"])
    assert draft.status_code == 200 and draft.json()["items"] == []
    assert database_state(migrated_engine) == after
    assert client.app.state.learning_llm.calls == ()


def test_no_candidate_and_budget_permission_do_not_register(signed_in, migrated_engine):
    client = signed_in
    client.app.state.learning_llm = ScriptedLearningLlmClient([])
    before = database_state(migrated_engine)
    assert client.get(TODAY).json()["reason"] == "BUDGET_UNAVAILABLE"
    assert_error(client.post(GENERATE, json={}), 409, "BUDGET_UNAVAILABLE")
    client.app.state.scripted_generation_allowed = True
    assert client.get(TODAY).json()["reason"] == "NO_ELIGIBLE_UNITS"
    assert_error(client.post(GENERATE, json={}), 409, "NO_ELIGIBLE_UNITS")
    assert database_state(migrated_engine) == before


@pytest.mark.parametrize(
    "path,method",
    [(TODAY, "get"), (GENERATE, "post"), ("/api/v1/quiz/sessions/" + str(uuid4()), "get")],
)
def test_admin_cookie_only(knowledge_client, path, method):
    kwargs = {"json": {}} if method == "post" else {}
    assert_error(getattr(knowledge_client, method)(path, **kwargs), 401, "AUTH_REQUIRED")
    assert_error(
        getattr(knowledge_client, method)(
            path, headers={"Authorization": "Bearer private"}, **kwargs
        ),
        403,
        "SCOPE_FORBIDDEN",
    )


@pytest.mark.parametrize("body", [{"date": "2026-12-01"}, {"model": "fake"}, [], None])
def test_post_accepts_only_empty_object(available, migrated_engine, body):
    before = database_state(migrated_engine)
    response = available.post(
        GENERATE,
        content=json.dumps(body),
        headers={"Content-Type": "application/json"},
    )
    assert_error(response, 422, "INVALID_INPUT")
    assert database_state(migrated_engine) == before


@pytest.mark.parametrize(
    "header,value,code",
    [
        ("Origin", "http://other.invalid", "ORIGIN_REJECTED"),
        ("X-CSRF-Token", "wrong", "CSRF_REJECTED"),
    ],
)
def test_post_origin_and_csrf(available, migrated_engine, header, value, code):
    before = database_state(migrated_engine)
    assert_error(available.post(GENERATE, json={}, headers={header: value}), 403, code)
    assert database_state(migrated_engine) == before


def test_duplicate_post_registers_one_day_and_job(available, migrated_engine):
    barrier = Barrier(2)

    def send():
        barrier.wait(timeout=5)
        return available.post(GENERATE, json={})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: send(), range(2)))
    assert all(r.status_code == 202 for r in responses), [r.text for r in responses]
    assert responses[0].json() == responses[1].json()
    with Session(migrated_engine) as session:
        assert session.scalar(select(func.count()).select_from(DailySession)) == 1
        assert session.scalar(select(func.count()).select_from(QuizGenerationJob)) == 1


def test_job_missing_uses_existing_daily_identity(available, migrated_engine):
    with Session(migrated_engine) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        day, deadline = session_window(now)
        daily_id = uuid4()
        session.execute(
            insert(DailySession).values(id=daily_id, session_date=day, deadline_at=deadline)
        )
    result = available.post(GENERATE, json={})
    assert result.status_code == 202 and result.json()["session"]["id"] == str(daily_id)


@pytest.mark.parametrize(
    "flag,reason",
    [
        ("recovery_required", "RECOVERY_REQUIRED"),
        ("projection_rebuild_required", "LEARNING_STATE_PENDING"),
    ],
)
def test_dirty_projection_or_recovery_blocks_new_but_not_read(
    available, migrated_engine, flag, reason
):
    with Session(migrated_engine) as session, session.begin():
        values = {flag: True}
        if flag == "recovery_required":
            values["recovery_epoch"] = uuid4()
            values["projection_rebuild_required"] = True
        session.execute(update(LearningControl).values(**values))
    before = database_state(migrated_engine)
    assert available.get(TODAY).json()["reason"] == reason
    assert_error(available.post(GENERATE, json={}), 409, reason)
    assert database_state(migrated_engine) == before


def test_commit_fence_rechecks_auth_and_rolls_back(available, migrated_engine, monkeypatch):
    original = api.require_api_admin
    calls = []

    def check(request, session, **kwargs):
        original(request, session, **kwargs)
        calls.append(True)
        if len(calls) == 2:
            from personal_learning_app.auth import AuthError

            raise AuthError(401, "AUTH_REQUIRED", "세션 만료")

    monkeypatch.setattr(api, "require_api_admin", check)
    before = database_state(migrated_engine)
    assert_error(available.post(GENERATE, json={}), 401, "AUTH_REQUIRED")
    assert len(calls) == 2 and database_state(migrated_engine) == before


def test_date_change_rolls_back_entire_registration(available, migrated_engine, monkeypatch):
    with Session(migrated_engine) as session:
        now = session.scalar(select(func.clock_timestamp()))
    day, deadline = session_window(now)
    clocks = iter([now, deadline])
    monkeypatch.setattr(quiz_today, "_now", lambda _: next(clocks))
    before = database_state(migrated_engine)
    assert_error(available.post(GENERATE, json={}), 409, "DATE_CHANGED")
    assert database_state(migrated_engine) == before


@pytest.mark.parametrize("status", ["BLOCKED_BY_BUDGET", "BLOCKED_BY_RECOVERY"])
def test_allowed_resume_keeps_id_snapshot_backoff_and_counters(available, migrated_engine, status):
    first = available.post(GENERATE, json={}).json()
    job_id = UUID(first["job"]["id"])
    with Session(migrated_engine) as session, session.begin():
        epoch = uuid4() if status == "BLOCKED_BY_RECOVERY" else None
        session.execute(update(LearningControl).values(recovery_epoch=epoch))
        now = session.scalar(select(func.clock_timestamp()))
        session.execute(
            update(QuizGenerationJob).values(
                status=status,
                recovery_epoch=epoch,
                recovery_previous_status="QUEUED" if epoch else None,
                recovery_approved_at=now if epoch else None,
                next_run_at=now + timedelta(minutes=5),
            )
        )
        session.execute(update(DailySession).values(generation_status=status))
    before = database_state(migrated_engine)
    assert available.get(TODAY).json()["generation_action"] == "RESUME"
    assert database_state(migrated_engine) == before
    result = available.post(GENERATE, json={})
    assert result.status_code == 202 and result.json()["job"]["id"] == str(job_id)
    after = database_state(migrated_engine)
    assert after["quiz_generation_jobs"][0] == before["quiz_generation_jobs"][0] | dict(
        status="QUEUED", recovery_previous_status=None
    )


def test_session_not_found_and_bad_id_are_safe(available):
    assert_error(available.get("/api/v1/quiz/sessions/" + str(uuid4())), 404, "SESSION_NOT_FOUND")
    response = available.get("/api/v1/quiz/sessions/not-a-uuid")
    assert response.status_code == 422 and response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("boundary", ["date", "knowledge"])
def test_final_boundary_after_auth_rolls_back_registration(
    available, migrated_engine, monkeypatch, boundary
):
    before = database_state(migrated_engine)
    if boundary == "date":
        with Session(migrated_engine) as session:
            now = session.scalar(select(func.clock_timestamp()))
        monkeypatch.setattr(api, "_now", lambda _: session_window(now)[1])
        code = "DATE_CHANGED"
    else:

        def expired(session, plan):
            raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")

        monkeypatch.setattr(api, "_check_current_knowledge", expired)
        code = "GENERATION_KNOWLEDGE_PENDING"
    assert_error(available.post(GENERATE, json={}), 409, code)
    assert database_state(migrated_engine) == before


def test_production_does_not_use_scripted_permission(available, migrated_engine):
    available.app.state.settings = available.app.state.settings.model_copy(
        update={"app_env": "production"}
    )
    before = database_state(migrated_engine)
    assert available.get(TODAY).json()["reason"] == "NOT_CONFIGURED"
    assert_error(available.post(GENERATE, json={}), 409, "NOT_CONFIGURED")
    assert database_state(migrated_engine) == before
    assert available.app.state.learning_llm.calls == ()


def test_oversized_plan_never_registers_and_reports_preparation_failure(
    available, migrated_engine, monkeypatch
):
    monkeypatch.setattr(quiz, "MAX_GENERATION_PLAN_BYTES", 1)
    before = database_state(migrated_engine)
    response = available.get(TODAY)
    assert response.status_code == 200 and response.json()["reason"] == "GENERATION_PLAN_INVALID"
    assert_error(available.post(GENERATE, json={}), 503, "QUIZ_UNAVAILABLE")
    assert database_state(migrated_engine) == before
    assert available.app.state.learning_llm.calls == ()


def test_recovery_job_without_local_approval_is_not_resumed(available, migrated_engine):
    available.post(GENERATE, json={})
    with Session(migrated_engine) as session, session.begin():
        epoch = uuid4()
        session.execute(update(LearningControl).values(recovery_epoch=epoch))
        session.execute(
            update(QuizGenerationJob).values(
                status="BLOCKED_BY_RECOVERY",
                recovery_epoch=epoch,
                recovery_previous_status="QUEUED",
            )
        )
        session.execute(update(DailySession).values(generation_status="BLOCKED_BY_RECOVERY"))
    before = database_state(migrated_engine)
    assert available.get(TODAY).json()["reason"] == "RECOVERY_APPROVAL_REQUIRED"
    assert_error(available.post(GENERATE, json={}), 409, "RECOVERY_APPROVAL_REQUIRED")
    assert database_state(migrated_engine) == before


def test_api_selection_runs_through_existing_worker_and_publishes_safe_questions(
    available, migrated_engine
):
    data = available.post(GENERATE, json={}).json()
    worker = LearningWorker(
        available.app.state.database,
        available.app.state.settings,
        learning_llm=available.app.state.learning_llm,
        budget_allowed=True,
    )
    assert not asyncio.run(worker.run_once())
    with Session(migrated_engine) as session:
        request = session.scalar(select(GenerationRequest))
        plan = GenerationPlan.model_validate_json(
            json.dumps(session.scalar(select(QuizGenerationJob)).input_snapshot)
        )
        request_id = request.id
    outputs = [
        generated_item(
            slot.slot_no,
            subjective=slot.recipe.format == "SUBJECTIVE",
            question=f"서로 다른 개발용 문제 {slot.slot_no}",
        )
        for slot in plan.slots
    ]
    worker.learning_llm = ScriptedLearningLlmClient(
        [ScriptedStep(request_id, "QUIZ_GENERATION", generation_response(*outputs))]
    )
    assert not asyncio.run(worker.run_once())
    public = available.get("/api/v1/quiz/sessions/" + data["session"]["id"])
    assert public.status_code == 200 and public.json()["generation_status"] == "READY"
    assert len(public.json()["items"]) == 4
    assert [item["format"] for item in public.json()["items"]] == ["MCQ"] * 3 + ["SUBJECTIVE"]
    assert all(item["availability"] == "AVAILABLE" for item in public.json()["items"])
    assert len(worker.learning_llm.calls) == 1
    before = database_state(migrated_engine)
    assert available.post(GENERATE, json={}).status_code == 200
    assert database_state(migrated_engine) == before
