import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from knowledge_helpers import assert_error
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply
from test_quiz_invalidation import changed
from test_quiz_item_storage import prepared as prepared
from test_quiz_response_input import submission
from test_quiz_response_storage import public_item as public_item

from personal_learning_app import (
    quiz_answers,
    quiz_grading_storage,
    quiz_outcome_storage,
    quiz_response_storage,
)
from personal_learning_app.api import quiz as api
from personal_learning_app.auth import AuthError
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_models import (
    DailySession,
)

pytestmark = pytest.mark.integration


def body(p, *, key=None):
    value = submission(
        answer={"format": "SUBJECTIVE", "text": "저장할 답변"}
        if p.output["format"] == "SUBJECTIVE"
        else {"format": "MCQ", "choice_id": "A"}
    )
    if key is not None:
        value["submission_key"] = key
    value["submission_key"] = str(value["submission_key"])
    return value


def path(p):
    return f"/api/v1/quiz/items/{p.item_id}"


@pytest.fixture
def answerable(public_item, monkeypatch):
    p = public_item
    for module in (quiz_answers, quiz_response_storage, quiz_outcome_storage, quiz_grading_storage):
        monkeypatch.setattr(module, "_now", lambda _: p.now)
    return p


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_submit_and_idempotent_read_only_result(answerable, signed_in):
    p = answerable
    assert_error(signed_in.get(path(p) + "/result"), 409, "RESULT_NOT_AVAILABLE")
    value = body(p)
    response = signed_in.post(path(p) + "/answers", json=value)
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["submission_status"] == "SAVED"
    assert data["grading_status"] == ("PENDING" if p.output["format"] == "SUBJECTIVE" else "GRADED")
    before = database_state(p.engine)
    assert signed_in.post(path(p) + "/answers", json=value).status_code == 200
    result = signed_in.get(path(p) + "/result")
    assert result.status_code == 200 and result.json()["answer"] == value["answer"]
    if p.output["format"] == "MCQ":
        assert result.json()["score"] == result.json()["max_score"] == 1
        assert result.json()["correct_choice_id"] == "A"
        assert result.json()["answer_choice_number"] == result.json()["correct_choice_number"] == 1
        assert result.json()["learning_status"] == "PENDING"
    else:
        assert result.json()["score"] is None and "rubric" not in result.json()
    summary = signed_in.get(f"/api/v1/quiz/sessions/{p.daily_id}/result").json()
    assert summary["progress"] == (
        "WAITING_FOR_GRADING" if p.output["format"] == "SUBJECTIVE" else "COMPLETED"
    )
    assert summary["total_max_score"] == (None if p.output["format"] == "SUBJECTIVE" else 1)
    for hidden in (
        "execution_token",
        "input_snapshot",
        "prompt_version",
        "request_id",
        "claim_snapshot",
    ):
        assert hidden not in result.text
    assert database_state(p.engine) == before


def test_duplicate_and_conflicting_requests_preserve_original(answerable, signed_in):
    p = answerable
    value = body(p)
    assert signed_in.post(path(p) + "/answers", json=value).status_code == 201
    before = database_state(p.engine)
    assert_error(
        signed_in.post(path(p) + "/answers", json=value | {"confidence": 1}),
        409,
        "SUBMISSION_CONFLICT",
    )
    assert_error(
        signed_in.post(path(p) + "/answers", json=value | {"submission_key": str(uuid4())}),
        409,
        "ALREADY_ANSWERED",
    )
    assert database_state(p.engine) == before


def test_concurrent_identical_submission_has_one_effect(answerable, signed_in):
    p = answerable
    value = body(p)
    barrier = Barrier(2)

    def submit(_):
        barrier.wait(timeout=5)
        return signed_in.post(path(p) + "/answers", json=value)

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(submit, range(2)))
    assert sorted(r.status_code for r in responses) == [200, 201], [r.text for r in responses]
    assert responses[0].json() == responses[1].json()
    after = database_state(p.engine)
    assert (
        len(after["responses"])
        == len(after["grading_outcomes"])
        == len(after["learning_events"])
        == 1
    )


@pytest.mark.parametrize("condition", ["auth", "date", "knowledge"])
def test_final_boundary_rolls_back_answer_result_and_learning(
    answerable, signed_in, monkeypatch, condition
):
    p = answerable
    if condition == "auth":
        original, calls = api.require_api_admin, []

        def check(request, session, **kwargs):
            original(request, session, **kwargs)
            calls.append(True)
            if len(calls) == 2:
                raise AuthError(401, "AUTH_REQUIRED", "세션 만료")

        monkeypatch.setattr(api, "require_api_admin", check)
        expected = (401, "AUTH_REQUIRED")
    elif condition == "date":
        with Session(p.engine) as session:
            deadline = session.get(DailySession, p.daily_id).deadline_at
        original = api.check_answer_commit

        def check(session, response):
            p.now = deadline
            original(session, response)

        monkeypatch.setattr(api, "check_answer_commit", check)
        expected = (409, "DATE_CHANGED")
    else:
        from personal_learning_app.quiz_storage import QuizStorageError

        def check(session, response):
            raise QuizStorageError("ITEM_KNOWLEDGE_PENDING")

        monkeypatch.setattr(api, "check_answer_commit", check)
        expected = (409, "ITEM_KNOWLEDGE_PENDING")
    before = database_state(p.engine)
    assert_error(signed_in.post(path(p) + "/answers", json=body(p)), *expected)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("condition", ["unknown", "private", "paused"])
def test_results_keep_publication_and_current_knowledge_boundary(answerable, signed_in, condition):
    p = answerable
    if condition == "private":
        with Session(p.engine) as session, session.begin():
            daily = session.get(DailySession, p.daily_id)
            daily.published_at, daily.status, daily.generation_status = None, "PLANNED", "RUNNING"
    else:
        assert signed_in.post(path(p) + "/answers", json=body(p)).status_code == 201
        if condition == "paused":
            with Session(p.engine) as session, session.begin():
                update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    before = database_state(p.engine)
    target = f"/api/v1/quiz/items/{uuid4()}" if condition == "unknown" else path(p)
    response = signed_in.get(target + "/result")
    if condition == "paused":
        assert response.status_code == 200
        assert response.json()["availability"] == "PAUSED_BY_KNOWLEDGE"
        assert response.json()["score"] == 1
    else:
        assert_error(response, 404, "ITEM_NOT_FOUND")
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "payload,code,status",
    [
        (b'{"confidence":1,"confidence":2}', "INVALID_INPUT", 422),
        (b'{"padding":"' + b"x" * (24 * 1024) + b'"}', "BODY_TOO_LARGE", 413),
    ],
)
def test_answer_json_boundary_cannot_be_overridden(answerable, signed_in, payload, code, status):
    p = answerable
    before = database_state(p.engine)
    assert_error(
        signed_in.post(
            path(p) + "/answers?max_body_bytes=1000000",
            content=payload,
            headers={"Content-Type": "application/json"},
        ),
        status,
        code,
    )
    assert database_state(p.engine) == before


def test_duplicate_after_midnight_and_invalidation_still_returns_saved(
    answerable, signed_in, monkeypatch
):
    p = answerable
    value = body(p)
    assert signed_in.post(path(p) + "/answers", json=value).status_code == 201
    apply(p.engine, changed(p, "OUTDATED"))
    p.now += timedelta(days=1)
    before = database_state(p.engine)
    response = signed_in.post(path(p) + "/answers", json=value)
    assert response.status_code == 200, response.text
    result = signed_in.get(path(p) + "/result").json()
    assert result["availability"] == "INVALIDATED" and result["score"] is None
    assert result["answer_choice_number"] == 1 and "correct_choice_number" not in result
    assert all(
        field not in result
        for field in ("claims", "feedback", "explanation", "correct_choice_id", "rubric")
    )
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"confidence": True},
        {"question_version": 2},
        {"submission_key": "invalid"},
        {"answer": {"format": "MCQ", "choice_id": "unknown"}},
    ],
)
def test_invalid_submission_does_not_create_effects(answerable, signed_in, value):
    p = answerable
    payload = body(p) | value if value else {}
    before = database_state(p.engine)
    assert_error(signed_in.post(path(p) + "/answers", json=payload), 422, "INVALID_ANSWER")
    assert database_state(p.engine) == before


@pytest.mark.parametrize("prepared", [True], indirect=True)
def test_large_subjective_body_keeps_auth_limit(answerable, signed_in):
    p = answerable
    value = body(p) | {"answer": {"format": "SUBJECTIVE", "text": "가" * 4000}}
    response = signed_in.post(
        path(p) + "/answers",
        content=json.dumps(value, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 201, response.text
    assert_error(
        signed_in.post("/api/v1/auth/login", json={"password": "p" * 5000}), 413, "BODY_TOO_LARGE"
    )


def test_personal_cookie_origin_and_csrf_required(answerable, knowledge_client, signed_in):
    p = answerable
    before = database_state(p.engine)
    assert_error(
        signed_in.post(path(p) + "/answers", json=body(p), headers={"X-CSRF-Token": "bad"}),
        403,
        "CSRF_REJECTED",
    )
    assert_error(
        signed_in.post(
            path(p) + "/answers", json=body(p), headers={"Origin": "http://elsewhere.invalid"}
        ),
        403,
        "ORIGIN_REJECTED",
    )
    assert_error(
        signed_in.get(path(p) + "/result", headers={"Authorization": "Bearer fake"}),
        403,
        "SCOPE_FORBIDDEN",
    )
    assert database_state(p.engine) == before
