import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest
from knowledge_helpers import assert_error
from learning_llm_helpers import generated_item, generation_response, grading_response
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for
from test_llm_policies import BODY, GRADE, KEY, LUNA, QUIZ, SOL
from test_openai_client import document
from test_quiz_today_api import GENERATE, TODAY
from test_quiz_today_api import available as available

from personal_learning_app import learning_worker, llm_budget, quiz_grading_execution
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_llm import QuizGenerationRequest
from personal_learning_app.learning_models import (
    GenerationRequest,
    GradingJob,
    GradingOutcome,
    LlmInputCount,
    QuizGenerationJob,
    QuizItem,
)
from personal_learning_app.openai_request import input_count_body
from personal_learning_app.openai_response import OpenAIAttempt
from personal_learning_app.quiz import GenerationPlan
from personal_learning_app.recovery import prepare_restore
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery

pytestmark = pytest.mark.integration
BUDGET = "/api/v1/llm/budget"
USAGE = "/api/v1/llm/usage"


@pytest.fixture
def live_path(available, migrated_engine, monkeypatch):
    client = available
    state = client.app.state
    state.learning_llm = None
    state.scripted_generation_allowed = False
    p = SimpleNamespace(
        api=client,
        engine=migrated_engine,
        worker=state.learning_worker,
        calls=[],
        count_failure=False,
        partial=False,
        on_send=None,
        on_count=None,
    )

    def respond(request):
        data = json.loads(request.content)
        counting = request.url.path == "/v1/responses/input_tokens"
        p.calls.append((counting, data))
        assert request.headers["authorization"] == f"Bearer {KEY}"
        if counting:
            if p.on_count:
                p.on_count()
            if p.count_failure:
                return httpx2.Response(503)
            return httpx2.Response(
                200, json={"object": "response.input_tokens", "input_tokens": 8000}
            )
        db = database_state(p.engine)
        assert len(db["llm_reservations"]) == sum(not count for count, _ in p.calls)
        assert request.url.path == "/v1/responses"
        if p.on_send:
            p.on_send()
        payload = json.loads(data["input"])
        if "slots" in payload:
            items = [
                generated_item(
                    s["slot_no"],
                    subjective=s["format"] == "SUBJECTIVE",
                    question=f"가상 문제 {s['slot_no']}",
                )
                for s in payload["slots"]
            ]
            output = generation_response(*(items[:1] if p.partial else items))
        else:
            assert db["responses"][0]["answer"]["text"] == payload["answer"]
            output = grading_response()
        result = document(output, data["model"])
        result["id"] = f"resp_{len(p.calls)}"
        return httpx2.Response(200, json=result)

    monkeypatch.setattr(httpx2, "AsyncHTTPTransport", lambda **kw: httpx2.MockTransport(respond))
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", "count-cost-risk-data-and-paid-approved")
    assert client.put(QUIZ, json=BODY).status_code == 200
    assert client.get(TODAY).json()["reason"] == "NOT_CONFIGURED"
    assert client.put(GRADE, json=BODY).status_code == 200
    return p


def tick(p):
    assert not asyncio.run(p.worker.run_once())


def start(p):
    assert p.api.get(TODAY).json()["generation_action"] == "START"
    assert p.api.post(GENERATE, json={}).status_code == 202
    tick(p)
    assert p.calls == []


def answer(p):
    with Session(p.engine) as session:
        item_id = session.scalar(select(QuizItem.id).where(QuizItem.format == "SUBJECTIVE"))
    body = {
        "submission_key": str(uuid4()),
        "confidence": 3,
        "question_version": 1,
        "answer": {"format": "SUBJECTIVE", "text": "가상 답변"},
    }
    path = f"/api/v1/quiz/items/{item_id}/answers"
    assert p.api.post(path, json=body).status_code == 201
    assert p.api.post(path, json=body).status_code == 200


def test_budget_auth(knowledge_client):
    assert_error(knowledge_client.get(USAGE), 401, "AUTH_REQUIRED")
    assert_error(knowledge_client.get(BUDGET), 401, "AUTH_REQUIRED")


def test_snapshot_and_committed_reservation_for_both_calls(live_path):
    p = live_path
    before = database_state(p.engine)
    assert p.api.get(BUDGET).json()["remaining_usd"] == "10"
    assert p.api.get(TODAY).json()["generation_action"] == "START"
    tick(p)
    assert database_state(p.engine) == before
    start(p)
    assert p.api.put(QUIZ, json=BODY | {"model": SOL, "expected_version": 1}).status_code == 200
    tick(p)
    assert p.api.get(TODAY).json()["session"]["generation_status"] == "READY"
    answer(p)
    assert p.api.put(GRADE, json=BODY | {"model": SOL, "expected_version": 1}).status_code == 200
    assert len(p.calls) == 2
    tick(p)
    assert [flag for flag, _ in p.calls] == [True, False, True, False]
    assert {v["model"] for _, v in p.calls} == {LUNA}
    db = database_state(p.engine)
    assert len(db["llm_cost_events"]) == len(db["llm_input_counts"]) == 2
    assert db["grading_outcomes"][0]["score"] == 2
    assert len(db["learning_events"]) == 1
    assert KEY not in str(db)
    view = p.api.get(BUDGET).json()
    assert Decimal(view["settled_usd"]) == Decimal("0.00262")
    assert Decimal(view["reserved_usd"]) == 0
    assert Decimal(view["remaining_usd"]) == Decimal("9.99738")
    for invalid in ("month=2026-13", "page=0", "page=1&page=2", "key=x"):
        assert_error(p.api.get(f"{USAGE}?{invalid}"), 422, "INVALID_INPUT")
    report = p.api.get(USAGE).json()
    assert report["budget"] | {"execution_approved": True} == view
    assert report["count"] == len(report["groups"]) == len(report["attempts"]) == 2
    assert p.api.get(f"{USAGE}?month={view['month']}&page=2").json()["attempts"] == []
    assert {a["purpose"] for a in report["attempts"]} == {"QUIZ_GENERATION", "SUBJECTIVE_GRADING"}
    for row in report["attempts"]:
        assert row["source"] == "SETTLED" and row["model"] == LUNA
        assert row["http_status"] == 200 and row["counted_input"] == 8000
        assert row["input_tokens"] == 6000 and row["output_tokens"] == 1500
        assert row["cached_tokens"] == 1000 and row["reasoning_tokens"] == 300
    assert sum(Decimal(row["amount_usd"]) for row in report["groups"]) == Decimal("0.00262")
    assert not any(
        word in str(report) for word in (KEY, "resp_", "가상 문제", "call_snapshot", "receipt")
    )
    assert len(p.calls) == 4 and database_state(p.engine) == db


def test_count_failure_closes_without_model_or_retry(live_path):
    p = live_path
    start(p)
    p.count_failure = True
    tick(p)
    tick(p)
    assert p.api.get(TODAY).json()["reason"] == "INPUT_COUNT_FAILED"
    assert len(p.calls) == 1
    db = database_state(p.engine)
    assert not db["llm_reservations"] and not db["generation_attempts"]


def test_insufficient_budget_rolls_back_start_and_requires_same_day_post(live_path, monkeypatch):
    p = live_path
    start(p)
    before = database_state(p.engine)["quiz_generation_jobs"][0]
    monkeypatch.setattr(llm_budget, "MONTHLY_LIMIT", Decimal("0.0045"))
    tick(p)
    assert len(p.calls) == 1
    assert p.api.get(TODAY).json()["reason"] == "BUDGET_UNAVAILABLE"
    assert_error(p.api.post(GENERATE, json={}), 409, "BUDGET_UNAVAILABLE")
    db = database_state(p.engine)
    assert not db["generation_attempts"] and not db["llm_reservations"]
    monkeypatch.setattr(llm_budget, "MONTHLY_LIMIT", Decimal("10"))
    tick(p)
    assert p.api.get(TODAY).json()["generation_action"] == "RESUME"
    assert len(p.calls) == 1
    assert p.api.post(GENERATE, json={}).json()["job"]["id"] == str(before["id"])
    tick(p)
    assert [count for count, _ in p.calls] == [True, False]
    with Session(p.engine) as session:
        assert session.get(QuizGenerationJob, before["id"]).status == "SUCCEEDED"


def test_partial_budget_publishes_only_valid_items(live_path, monkeypatch):
    p = live_path
    start(p)
    p.partial = True
    tick(p)
    monkeypatch.setattr(llm_budget, "MONTHLY_LIMIT", Decimal("0.00131"))
    tick(p)
    view = p.api.get(TODAY).json()
    assert view["session"]["generation_status"] == "PARTIAL"
    assert view["session"]["published_count"] == 1
    assert view["generation_action"] == "NONE" and len(p.calls) == 2


@pytest.mark.parametrize("reason", ["INPUT_COUNT_FAILED", "BUDGET_UNAVAILABLE", "NOT_CONFIGURED"])
def test_ungraded_preserves_original_and_does_not_retry(live_path, monkeypatch, reason):
    p = live_path
    start(p)
    tick(p)
    if reason == "NOT_CONFIGURED":
        monkeypatch.delenv("OPENAI_EXECUTION_APPROVAL")
    answer(p)
    if reason == "BUDGET_UNAVAILABLE":
        monkeypatch.setattr(llm_budget, "MONTHLY_LIMIT", Decimal("0.00131"))
    p.count_failure = True
    tick(p)
    tick(p)
    with Session(p.engine) as session:
        outcome = session.scalar(select(GradingOutcome))
        assert outcome.reason == reason and outcome.score is None
        assert outcome.status == ("SKIPPED_BUDGET" if reason == "BUDGET_UNAVAILABLE" else "FAILED")
    db = database_state(p.engine)
    assert len(db["responses"]) == 1 and not db["grading_attempts"] and not db["learning_events"]
    assert len(p.calls) == (3 if reason == "INPUT_COUNT_FAILED" else 2)


def test_missing_count_after_interruption_never_resends(live_path, monkeypatch):
    p = live_path
    start(p)
    with Session(p.engine) as session, session.begin():
        row = session.scalar(select(GenerationRequest))
        job = session.get(QuizGenerationJob, row.job_id)
        plan = GenerationPlan.model_validate_json(json.dumps(job.input_snapshot))
        request = QuizGenerationRequest.model_validate_json(json.dumps(row.input_snapshot))
        digest = sha256(input_count_body(plan.execution.policy, request)).hexdigest()
        session.add(LlmInputCount(request_id=row.id, body_hash=digest))
    monkeypatch.setattr(llm_budget, "MONTHLY_LIMIT", Decimal("0"))
    tick(p)
    assert not p.calls
    assert p.api.get(TODAY).json()["reason"] == "INPUT_COUNT_FAILED"


def test_recovery_closes_unconfigured_grading_without_replacing_policy(live_path, monkeypatch):
    p = live_path
    start(p)
    tick(p)
    monkeypatch.delenv("OPENAI_EXECUTION_APPROVAL")
    answer(p)
    prepare_restore(p.engine)
    value = document_for(revision=43)
    value["concepts"][0]["learning_objectives"] = [
        "RECALL",
        "UNDERSTAND",
        "COMPARE",
        "APPLY",
        "ANALYZE",
    ]
    apply(p.engine, value)
    args = p.api.app.state.settings, None, False
    plan = plan_recovery(p.engine, *args)
    assert any(d.action == "FAIL" and d.reason == "NOT_CONFIGURED" for d in plan.decisions)
    resume_recovery(p.engine, plan, *args)
    db = database_state(p.engine)
    assert db["grading_outcomes"][0]["reason"] == "NOT_CONFIGURED"
    assert len(db["responses"]) == 1 and not db["grading_attempts"] and len(p.calls) == 2


def test_cost_review_pauses_paid_grading_before_claim(live_path):
    p = live_path
    start(p)
    tick(p)
    answer(p)
    attempt = database_state(p.engine)["llm_reservations"][0]["attempt_id"]
    with Session(p.engine) as session, session.begin():
        llm_budget.record_cost(session, attempt, OpenAIAttempt(model="unexpected"))
    assert p.api.get(BUDGET).json()["reconciliation_required"]
    row = p.api.get(USAGE).json()["attempts"][0]
    assert row["review_required"] and row["source"] == "SETTLED"
    before = database_state(p.engine)
    tick(p)
    assert database_state(p.engine) == before and len(p.calls) == 2


def test_pending_generation_reports_revoked_approval_without_sending(live_path, monkeypatch):
    p = live_path
    start(p)
    monkeypatch.delenv("OPENAI_EXECUTION_APPROVAL")
    tick(p)
    assert p.api.get(TODAY).json()["reason"] == "NOT_CONFIGURED"
    assert not p.calls


def test_partial_count_failure_publishes_only_completed_items(live_path):
    p = live_path
    start(p)
    p.partial = True
    tick(p)
    p.count_failure = True
    tick(p)
    tick(p)
    view = p.api.get(TODAY).json()
    assert view["session"]["generation_status"] == "PARTIAL"
    assert view["session"]["published_count"] == 1
    assert [flag for flag, _ in p.calls] == [True, False, True]


def test_retry_uses_original_count_and_new_reservation_after_restart(live_path, monkeypatch):
    p = live_path
    start(p)
    tick(p)
    answer(p)

    def timeout():
        raise httpx2.ReadTimeout("lost")

    p.on_send = timeout
    tick(p)
    view = p.api.get(BUDGET).json()
    assert Decimal(view["reserved_usd"]) == Decimal("0.005096")
    with Session(p.engine) as session:
        now = session.scalar(select(GradingJob.next_run_at)) + timedelta(seconds=1)
    p.on_send = None
    p.worker = learning_worker.LearningWorker(p.api.app.state.database, p.api.app.state.settings)
    for module in (learning_worker, quiz_grading_execution):
        monkeypatch.setattr(module, "_now", lambda _: now)
    tick(p)
    db = database_state(p.engine)
    assert [flag for flag, _ in p.calls] == [True, False, True, False, False]
    assert p.calls[-2] == p.calls[-1]
    assert len(db["llm_reservations"]) == 3
    report = p.api.get(USAGE).json()
    assert report["count"] == 3
    (pending,) = [a for a in report["attempts"] if a["source"] == "PENDING"]
    assert pending["input_tokens"] is None and pending["settled_usd"] is None
    assert Decimal(pending["amount_usd"]) == Decimal("0.005096")
    assert db["grading_outcomes"][0]["score"] == 2
    assert Decimal(p.api.get(BUDGET).json()["reserved_usd"]) == Decimal("0.005096")


@pytest.mark.parametrize("phase", ["before", "count", "model", "temporary"])
def test_grading_rechecks_permanent_invalidation_and_settles_late_response(live_path, phase):
    p = live_path
    start(p)
    tick(p)
    answer(p)

    def invalidate():
        value = document_for(revision=43)
        value["concepts"] = []
        value["claims"] = []
        apply(p.engine, value)

    if phase == "temporary":
        with Session(p.engine) as session, session.begin():
            update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    elif phase == "before":
        invalidate()
    elif phase == "count":
        p.on_count = invalidate
    else:
        p.on_send = invalidate
    asyncio.run(p.worker.run_once())
    db = database_state(p.engine)
    assert len(p.calls) == {"before": 2, "count": 3, "model": 4, "temporary": 4}[phase]
    assert len(db["llm_cost_events"]) == (2 if phase in {"model", "temporary"} else 1)
    assert all(e["status"] == "SETTLED" for e in db["llm_cost_events"])
    outcome = db["grading_outcomes"][0]
    assert outcome["status"] == ("GRADED" if phase == "temporary" else "INVALIDATED")
    if phase != "temporary":
        assert outcome["score"] is None
        assert all(e["event_type"] != "GRADED" for e in db["learning_events"])
