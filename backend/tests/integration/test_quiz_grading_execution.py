import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from learning_llm_helpers import grading_response
from sqlalchemy import event, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply
from test_quiz_answer_api import answerable as answerable
from test_quiz_answer_api import body, path
from test_quiz_invalidation import changed
from test_quiz_item_storage import prepared as prepared
from test_quiz_response_storage import public_item as public_item

from personal_learning_app import (
    learning_replay_input,
    learning_replay_publication,
    learning_replay_storage,
    learning_worker,
    quiz_item_storage,
)
from personal_learning_app import quiz_grading_execution as execution
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_llm import LearningLlmError
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient, ScriptedStep
from personal_learning_app.learning_models import (
    GradingAttempt,
    GradingJob,
    LearningUnitState,
    QuizGenerationJob,
)
from personal_learning_app.learning_worker import LearningWorker
from personal_learning_app.quiz_grading import GradingPlan
from personal_learning_app.quiz_grading_execution import claim_grading
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = [pytest.mark.integration, pytest.mark.parametrize("prepared", [True], indirect=True)]


@pytest.fixture
def grading(answerable, signed_in, monkeypatch):
    p = answerable
    for module in (
        learning_replay_input,
        learning_replay_publication,
        learning_replay_storage,
        quiz_item_storage,
    ):
        monkeypatch.setattr(module, "_now", lambda _: p.now)
    assert signed_in.post(path(p) + "/answers", json=body(p)).status_code == 201
    with Session(p.engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(
                status="SUCCEEDED", execution_token=None, lease_expires_at=None
            )
        )
        job = session.scalar(select(GradingJob))
        p.grading_id, p.response_id = job.id, job.response_id
        p.request = GradingPlan.model_validate_json(json.dumps(job.input_snapshot)).request
    monkeypatch.setattr(execution, "_now", lambda _: p.now)
    monkeypatch.setattr(learning_worker, "_now", lambda _: p.now)
    monkeypatch.setattr(execution.random, "uniform", lambda a, b: 0.5)
    p.client = signed_in
    p.worker = LearningWorker(
        signed_in.app.state.database,
        signed_in.app.state.settings,
        learning_llm=ScriptedLearningLlmClient([]),
        budget_allowed=True,
    )
    return p


def llm(p, *, raw=None, error=None, uncertain=False, count=1):
    return ScriptedLearningLlmClient(
        [
            ScriptedStep(
                p.request.request_id,
                "SUBJECTIVE_GRADING",
                response=raw
                if raw is not None
                else grading_response(uncertain=uncertain)
                if error is None
                else None,
                error=error,
            )
            for _ in range(count)
        ]
    )


def tick(p):
    return asyncio.run(p.worker.run_once())


def test_commit_before_call_and_result_progress_replay(grading, monkeypatch):
    p = grading
    p.worker.learning_llm = llm(p)
    original = p.worker.learning_llm.grade_subjective

    async def probe(request):
        assert p.worker.engine.pool.checkedout() == 0
        state = database_state(p.engine)
        assert state["grading_attempts"][0]["status"] == "STARTED"
        assert len(state["responses"]) == 1 and not state["grading_outcomes"]
        assert request == p.request
        return await original(request)

    monkeypatch.setattr(p.worker.learning_llm, "grade_subjective", probe)
    assert not tick(p)
    state = database_state(p.engine)
    assert state["grading_outcomes"][0]["score"] == 2
    assert state["grading_attempts"][0]["status"] == "RESPONDED"
    assert state["grading_jobs"][0]["status"] == "SUCCEEDED"
    assert state["daily_sessions"][0]["status"] == "COMPLETED"
    assert state["learning_control"][0]["source_version"] == 1
    result = p.client.get(path(p) + "/result").json()
    assert result["grading_status"] == "GRADED" and result["learning_status"] == "PENDING"
    assert result["score"] == 2 and result["max_score"] == 3 and result["rubric"]
    assert not tick(p)
    with Session(p.engine) as session:
        assert session.scalar(select(LearningUnitState.effective_answer_count)) == 1
    assert p.client.get(path(p) + "/result").json()["learning_status"] == "APPLIED"
    assert len(p.worker.learning_llm.calls) == 1


@pytest.mark.parametrize(
    "error,status,reason",
    [
        (LearningLlmError("INVALID_OUTPUT"), "FAILED", "INVALID_OUTPUT"),
        (LearningLlmError("OUTPUT_TOO_LARGE"), "FAILED", "INVALID_OUTPUT"),
        (LearningLlmError("PERMANENT_ERROR"), "FAILED", "PERMANENT_ERROR"),
        (LearningLlmError("BUDGET_UNAVAILABLE"), "SKIPPED_BUDGET", "BUDGET_UNAVAILABLE"),
    ],
)
def test_permanent_and_format_failure_is_final_null_once(grading, error, status, reason):
    p = grading
    p.worker.learning_llm = llm(p, error=error)
    assert not tick(p)
    result = p.client.get(path(p) + "/result").json()
    assert result["grading_status"] == status and result["score"] is None
    assert result["reason"] == reason
    before = database_state(p.engine)
    assert not tick(p)
    assert len(p.worker.learning_llm.calls) == 1
    assert database_state(p.engine) == before
    assert not before["learning_events"]
    assert before["daily_sessions"][0]["status"] == "COMPLETED_WITH_UNGRADED"


def test_uncertain_output_is_final_not_zero(grading):
    p = grading
    p.worker.learning_llm = llm(p, uncertain=True)
    assert not tick(p)
    data = p.client.get(f"/api/v1/quiz/sessions/{p.daily_id}/result").json()
    assert data["progress"] == "COMPLETED_WITH_UNGRADED"
    assert data["total_score"] is data["total_max_score"] is None
    assert not database_state(p.engine)["learning_events"]


@pytest.mark.parametrize("code", ["TIMEOUT", "TRANSIENT_ERROR", "RATE_LIMITED"])
def test_transport_attempts_respect_backoff_and_stop_at_three(grading, code):
    p = grading
    p.worker.learning_llm = llm(p, error=LearningLlmError(code, retry_after_seconds=20), count=3)
    for number in range(1, 4):
        assert not tick(p)
        state = database_state(p.engine)
        assert len(state["grading_attempts"]) == number
        assert max(a["attempt_no"] for a in state["grading_attempts"]) == number
        if number < 3:
            assert state["grading_jobs"][0]["status"] == "RETRY_WAIT"
            assert state["grading_jobs"][0]["next_run_at"] == p.now + timedelta(seconds=20)
            before = database_state(p.engine)
            assert not tick(p) and database_state(p.engine) == before
            p.now += timedelta(seconds=20)
    assert len(p.worker.learning_llm.calls) == 3
    assert state["grading_outcomes"][0]["reason"] == "ATTEMPTS_EXHAUSTED"
    assert state["grading_outcomes"][0]["score"] is None
    before = database_state(p.engine)
    assert not tick(p) and database_state(p.engine) == before


@pytest.mark.parametrize(
    "permission,reason", [(False, "BUDGET_UNAVAILABLE"), (None, "NOT_CONFIGURED")]
)
def test_missing_permission_never_calls_or_records_started(grading, permission, reason):
    p = grading
    p.worker.budget_allowed = False
    p.worker.learning_llm = llm(p) if permission is False else None
    assert not tick(p)
    state = database_state(p.engine)
    assert not state["grading_attempts"]
    assert state["grading_outcomes"][0]["reason"] == reason
    assert state["grading_outcomes"][0]["score"] is None


def test_accepted_answer_continues_next_day_and_during_temporary_block(grading):
    p = grading
    with Session(p.engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    p.now += timedelta(days=1)
    p.worker.learning_llm = llm(p)
    assert not tick(p)
    assert database_state(p.engine)["grading_outcomes"][0]["status"] == "GRADED"


@pytest.mark.parametrize("restore", [False, True])
def test_import_or_restore_during_call_rejects_late_result(grading, monkeypatch, restore):
    p = grading
    p.worker.learning_llm = llm(p)
    original = p.worker.learning_llm.grade_subjective

    async def mutate(request):
        result = await original(request)
        if restore:
            prepare_restore(p.engine)
        else:
            apply(p.engine, changed(p, "OUTDATED"))
        return result

    monkeypatch.setattr(p.worker.learning_llm, "grade_subjective", mutate)
    assert tick(p)
    state = database_state(p.engine)
    assert state["grading_attempts"][0]["status"] == "STARTED"
    assert not any(e["event_type"] == "GRADED" for e in state["learning_events"])
    assert state["grading_jobs"][0]["status"] == ("BLOCKED_BY_RECOVERY" if restore else "CANCELLED")
    if not restore:
        assert state["grading_outcomes"][0]["status"] == "INVALIDATED"


def test_reclaim_preserves_started_calls_and_exhausts_without_fourth_call(grading):
    p = grading
    for _ in range(3):
        with Session(p.engine) as session, session.begin():
            claim = claim_grading(session, p.grading_id)
        assert claim is not None
        assert (
            execution._prepare(p.engine, claim, uuid4(), p.worker.settings, llm(p), True)
            == p.request
        )
        p.now += timedelta(seconds=61)
    p.worker.learning_llm = llm(p)
    assert not tick(p)
    state = database_state(p.engine)
    assert len(state["grading_attempts"]) == 3
    assert all(a["status"] == "STARTED" for a in state["grading_attempts"])
    assert not p.worker.learning_llm.calls
    assert state["grading_outcomes"][0]["reason"] == "ATTEMPTS_EXHAUSTED"


def test_attempt_identity_and_finished_history_are_immutable(grading):
    p = grading
    p.worker.learning_llm = llm(p)
    assert not tick(p)
    before = database_state(p.engine)
    for values in (dict(status="STARTED", finished_at=None, result=None), dict(attempt_no=2)):
        with pytest.raises(IntegrityError):
            with p.engine.begin() as connection:
                connection.execute(update(GradingAttempt).values(**values))
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "raw", [b"broken JSON", grading_response().replace(b'"score": 2', b'"score": 3')]
)
def test_malformed_output_is_not_retried(grading, raw):
    p = grading
    p.worker.learning_llm = llm(p, raw=raw)
    assert not tick(p)
    state = database_state(p.engine)
    assert state["grading_outcomes"][0]["reason"] == "INVALID_OUTPUT"
    assert state["grading_attempts"][0]["error_code"] == "INVALID_OUTPUT"
    assert not tick(p) and len(p.worker.learning_llm.calls) == 1


def test_two_workers_do_not_call_for_same_live_job(grading, monkeypatch):
    p = grading
    p.worker.learning_llm = llm(p)
    original = p.worker.learning_llm.grade_subjective

    async def overlap(request):
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(tick, p).result(timeout=5) is False
        return await original(request)

    monkeypatch.setattr(p.worker.learning_llm, "grade_subjective", overlap)
    assert not tick(p)
    assert len(p.worker.learning_llm.calls) == 1
    state = database_state(p.engine)
    assert len(state["grading_attempts"]) == len(state["learning_events"]) == 1


def test_expired_owner_cannot_finish_after_takeover(grading):
    p = grading
    with Session(p.engine) as session, session.begin():
        old = claim_grading(session, p.grading_id)
    attempt_id = uuid4()
    execution._prepare(p.engine, old, attempt_id, p.worker.settings, llm(p), True)
    p.now += timedelta(seconds=61)
    with Session(p.engine) as session, session.begin():
        new = claim_grading(session, p.grading_id)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="EXECUTION_REPLACED"):
        execution._finish(p.engine, old, attempt_id, LearningLlmError("TIMEOUT"))
    assert database_state(p.engine) == before
    assert new.execution_token != old.execution_token
    asyncio.run(
        execution.grade_scripted_response(
            p.engine, new, settings=p.worker.settings, learning_llm=llm(p), budget_allowed=True
        )
    )
    after = database_state(p.engine)
    assert len(after["grading_attempts"]) == 2 and len(after["learning_events"]) == 1
    assert (
        next(a for a in after["grading_attempts"] if a["id"] == attempt_id)["status"] == "STARTED"
    )


def test_outcome_commit_failure_rolls_back_result_and_consumes_original_attempt(grading):
    p = grading
    p.worker.learning_llm = llm(p)

    def fail(connection):
        raise RuntimeError("injected grading commit failure")

    # claim·STARTED 저장 뒤, 결과 트랜잭션의 commit만 실패시킵니다.
    original = p.worker.learning_llm.grade_subjective

    async def arm(request):
        result = await original(request)
        event.listen(p.worker.engine, "commit", fail, once=True)
        return result

    p.worker.learning_llm.grade_subjective = arm
    try:
        assert tick(p)
    finally:
        event.remove(p.worker.engine, "commit", fail)
    state = database_state(p.engine)
    assert state["grading_attempts"][0]["status"] == "STARTED"
    assert len(state["responses"]) == 1 and not state["grading_outcomes"]
    assert not state["learning_events"]
    assert state["daily_sessions"][0]["status"] == "WAITING_FOR_GRADING"
    p.now += timedelta(seconds=5)
    # 새 worker도 DB의 첫 시도를 보존하고 두 번째 시도로 이어갑니다.
    p.worker = LearningWorker(
        p.worker.database, p.worker.settings, learning_llm=llm(p), budget_allowed=True
    )
    assert not tick(p)
    state = database_state(p.engine)
    assert len(state["grading_attempts"]) == 2 and len(state["learning_events"]) == 1


def test_restart_preserves_backoff_and_fixed_request(grading):
    p = grading
    p.worker.learning_llm = llm(p, error=LearningLlmError("TIMEOUT"))
    assert not tick(p)
    state = database_state(p.engine)
    assert state["grading_jobs"][0]["next_run_at"] == p.now + timedelta(seconds=2.5)
    p.worker = LearningWorker(
        p.worker.database, p.worker.settings, learning_llm=llm(p), budget_allowed=True
    )
    p.now += timedelta(seconds=2)
    assert not tick(p) and not p.worker.learning_llm.calls
    p.now += timedelta(seconds=0.5)
    assert not tick(p) and p.worker.learning_llm.calls == (
        ("SUBJECTIVE_GRADING", p.request.request_id),
    )
    assert len(database_state(p.engine)["grading_attempts"]) == 2


def test_lease_expiry_during_progress_update_rolls_back_entire_finish(grading, monkeypatch):
    p = grading
    original = execution.refresh_response_progress

    def expire(session, response_id, now):
        original(session, response_id, now)
        p.now += timedelta(seconds=61)

    monkeypatch.setattr(execution, "refresh_response_progress", expire)
    p.worker.learning_llm = llm(p)
    assert tick(p)
    state = database_state(p.engine)
    assert state["grading_attempts"][0]["status"] == "STARTED"
    assert not state["grading_outcomes"] and not state["learning_events"]
    assert state["daily_sessions"][0]["status"] == "WAITING_FOR_GRADING"


def test_restore_before_claim_does_not_call_or_reactivate_job(grading):
    p = grading
    prepare_restore(p.engine)
    before = database_state(p.engine)
    p.worker.learning_llm = llm(p)
    assert not tick(p) and not p.worker.learning_llm.calls
    assert database_state(p.engine) == before
