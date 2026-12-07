import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply
from test_quiz_invalidation import changed
from test_quiz_item_storage import prepared as prepared
from test_quiz_item_storage import save
from test_quiz_response_input import submission
from test_quiz_response_storage import accept
from test_quiz_response_storage import public_item as public_item

from personal_learning_app import quiz_storage, quiz_today
from personal_learning_app.api import quiz as api
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient
from personal_learning_app.learning_models import DailySession, LearningControl, QuizGenerationJob

pytestmark = pytest.mark.integration


def path(p):
    return f"/api/v1/quiz/sessions/{p.daily_id}"


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_question_dto_allows_only_public_fields(public_item, signed_in):
    p = public_item
    before = database_state(p.engine)
    response = signed_in.get(path(p))
    assert response.status_code == 200, response.text
    data = response.json()
    expected = {
        "id": str(p.item_id),
        "question_version": 1,
        "slot_no": 1,
        "format": p.output["format"],
        "answered": False,
        "availability": "AVAILABLE",
        "reasons": [],
        "question": p.output["question"],
    }
    if p.output["format"] == "MCQ":
        expected["choices"] = p.output["choices"]
    assert data["items"] == [expected]
    assert data["progress"] == "READY" and data["valid_count"] == 1
    for value in (
        "correct_choice_id",
        "explanation",
        "rubric",
        "example_answer",
        "claim_ids",
        "input_snapshot",
        "claim_snapshot",
        "statement",
        "execution_token",
        "parameters",
        "self_check_passed",
    ):
        assert value not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert database_state(p.engine) == before


def test_unpublished_draft_has_no_question_metadata_or_secrets(prepared, signed_in):
    p = prepared
    save(p)
    before = database_state(p.engine)
    data = signed_in.get(path(p)).json()
    assert data["items"] == [] and data["published_count"] == 0
    assert p.output["question"] not in str(data)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("condition", ["disabled", "importing", "expired", "permanent"])
def test_unsafe_question_hidden_without_writing(public_item, signed_in, condition):
    p = public_item
    if condition in {"disabled", "importing"}:
        from personal_learning_app.knowledge_models import KnowledgeScope

        with Session(p.engine) as session, session.begin():
            if condition == "disabled":
                update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
            else:
                session.execute(update(KnowledgeScope).values(sync_state="BLOCKED"))
    else:
        document = changed(p, "OUTDATED") if condition == "permanent" else changed(p, "unchanged")
        if condition == "expired":
            for core in document["claims"]:
                core["verification"].update(
                    revision=2,
                    record_id=core["verification"]["record_id"] + ":2",
                    valid_until="2026-11-29T01:00:00Z",
                )
        apply(p.engine, document)
    before = database_state(p.engine)
    response = signed_in.get(path(p))
    assert response.status_code == 200, response.text
    question = response.json()["items"][0]
    assert question["question"] is None and "choices" not in question
    assert question["availability"] == (
        "INVALIDATED" if condition == "permanent" else "PAUSED_BY_KNOWLEDGE"
    )
    assert question["reasons"]
    assert database_state(p.engine) == before


def test_answer_and_pending_grading_progress_are_read_only(public_item, signed_in):
    p = public_item
    accept(p, submission())
    before = database_state(p.engine)
    data = signed_in.get(path(p)).json()
    assert data["items"][0]["answered"] is True
    assert data["progress"] == "WAITING_FOR_GRADING"
    assert data["pending_grading_count"] == data["answered_count"] == 1
    assert database_state(p.engine) == before


def test_deadline_progress_is_computed_without_closing_or_reclaiming(
    public_item, signed_in, monkeypatch
):
    p = public_item
    with Session(p.engine) as session:
        daily = session.get(DailySession, p.daily_id)
        deadline = daily.deadline_at
    monkeypatch.setattr(api, "_now", lambda _: deadline)
    before = database_state(p.engine)
    data = signed_in.get(path(p)).json()
    assert data["progress"] == "ABANDONED"
    assert before["daily_sessions"][0]["status"] == "READY"
    assert database_state(p.engine) == before


def test_public_session_reused_even_when_projection_pending_and_unconfigured(
    public_item, signed_in
):
    p = public_item
    with Session(p.engine) as session, session.begin():
        session.execute(update(LearningControl).values(projection_rebuild_required=True))
        session.execute(
            update(QuizGenerationJob).values(
                status="SUCCEEDED", execution_token=None, lease_expires_at=None
            )
        )
    before = database_state(p.engine)
    response = signed_in.post("/api/v1/quiz/today/generate", json={})
    assert response.status_code == 200, response.text
    assert response.json()["session"]["id"] == str(p.daily_id)
    assert response.json()["learning_state"]["pending"]
    assert database_state(p.engine) == before


def test_next_day_get_does_not_close_previous_session_but_generation_post_does(
    public_item, signed_in, monkeypatch
):
    p = public_item
    with Session(p.engine) as session:
        now = session.get(DailySession, p.daily_id).deadline_at
    monkeypatch.setattr(quiz_today, "_now", lambda _: now)
    monkeypatch.setattr(quiz_storage, "_now", lambda _: now)
    monkeypatch.setattr(api, "_now", lambda _: now)
    signed_in.app.state.learning_llm = ScriptedLearningLlmClient([])
    signed_in.app.state.scripted_generation_allowed = True
    before = database_state(p.engine)
    assert signed_in.get("/api/v1/quiz/today").json()["generation_action"] == "START"
    assert database_state(p.engine) == before
    response = signed_in.post("/api/v1/quiz/today/generate", json={})
    assert response.status_code == 202, response.text
    with Session(p.engine) as session:
        old = session.get(DailySession, p.daily_id)
        assert old.status == "ABANDONED" and old.closed_at == now
