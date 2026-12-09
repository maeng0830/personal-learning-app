from datetime import timedelta
from uuid import UUID

import pytest
from knowledge_helpers import assert_error
from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for
from test_learning_replay_execution import ready as ready
from test_learning_replay_publication import calculate, publish
from test_quiz_today_api import available as available

from personal_learning_app import learning_queries
from personal_learning_app.api import learning as learning_api
from personal_learning_app.api import quiz as quiz_api
from personal_learning_app.auth import AuthError
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_models import (
    DailySession,
    LearningControl,
    LearningUnitState,
    RecipeState,
)
from personal_learning_app.quiz import session_window
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration
HISTORY = "/api/v1/quiz/history"
SUMMARY = "/api/v1/learning/summary"


def seed_sessions(engine, count=23):
    with Session(engine) as session, session.begin():
        day, deadline = session_window(session.scalar(select(func.clock_timestamp())))
        session.execute(
            insert(DailySession),
            [
                dict(
                    id=UUID(int=i + 1),
                    session_date=day - timedelta(days=i),
                    deadline_at=deadline - timedelta(days=i),
                )
                for i in range(count)
            ],
        )


def test_history_pages_are_stable_read_only_and_do_not_expose_questions(signed_in, migrated_engine):
    seed_sessions(migrated_engine)
    before = database_state(migrated_engine)
    first = signed_in.get(HISTORY)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    data = first.json()
    assert len(data["items"]) == 20 and data["next_cursor"]
    assert data["items"][0]["progress"] == "PLANNED"
    assert data["items"][1]["progress"] == "ABANDONED"
    assert all("items" not in row and row["published_count"] == 0 for row in data["items"])
    second = signed_in.get(HISTORY, params={"cursor": data["next_cursor"]}).json()
    assert len(second["items"]) == 3 and second["next_cursor"] is None
    ids = [row["id"] for row in data["items"] + second["items"]]
    assert ids == [str(UUID(int=i)) for i in range(1, 24)]
    assert database_state(migrated_engine) == before
    assert signed_in.get(HISTORY, params={"limit": "100"}).json()["next_cursor"] is None


def test_history_empty_and_single_page(signed_in, migrated_engine):
    assert signed_in.get(HISTORY).json() == {"items": [], "next_cursor": None}
    seed_sessions(migrated_engine, count=3)
    first = signed_in.get(HISTORY, params={"limit": "1"}).json()
    second = signed_in.get(HISTORY, params={"limit": "1", "cursor": first["next_cursor"]}).json()
    assert first["items"][0]["id"] == str(UUID(int=1))
    assert second["items"][0]["id"] == str(UUID(int=2))


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=101",
        "limit=01",
        "limit=-1",
        "limit=1.0",
        "limit=abc",
        "limit=2&limit=3",
        "cursor=",
        "cursor=bad",
        "cursor=a&cursor=b",
        "offset=1",
        "cursor=2026-99-99_00000000-0000-0000-0000-000000000001",
        "cursor=2026-12-01_00000000000000000000000000000001",
    ],
)
def test_history_rejects_ambiguous_or_noncanonical_query(signed_in, query):
    assert_error(signed_in.get(HISTORY + "?" + query), 422, "INVALID_INPUT")


@pytest.mark.parametrize("path", [HISTORY, SUMMARY])
def test_overview_requires_cookie_and_rejects_bearer(signed_in, path):
    assert_error(
        signed_in.get(path, headers={"Authorization": "Bearer fake"}), 403, "SCOPE_FORBIDDEN"
    )
    signed_in.cookies.clear()
    assert_error(signed_in.get(path), 401, "AUTH_REQUIRED")


def test_summary_new_catalog_never_registers_identities_or_starts_jobs(available, migrated_engine):
    before = database_state(migrated_engine)
    response = available.get(SUMMARY)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["published_source_version"] == data["source_version"] == "0"
    assert data["counts"] == dict(studied=0, new=5, due=0, misconception=0, blocked_studied=0)
    assert len(data["new_units"]) == 5 and data["weakest_units"] == []
    assert all(
        row["theta"] is None and row["effective_answer_count"] == "0" for row in data["new_units"]
    )
    assert database_state(migrated_engine) == before
    assert available.app.state.learning_llm.calls == ()


@pytest.fixture
def published(ready, signed_in, monkeypatch):
    p = ready
    calculation = calculate(p)
    publish(p, calculation)
    p.state = calculation.projection.units[0]
    p.now = p.state.next_review_at
    monkeypatch.setattr(learning_api, "_now", lambda _: p.now)
    return p


def test_summary_published_values_due_and_risk_are_read_only(published, signed_in):
    p = published
    before = database_state(p.engine)
    data = signed_in.get(SUMMARY).json()
    assert data["projection_available"] and not data["pending"]
    assert (
        data["counts"]["studied"] == data["counts"]["due"] == data["counts"]["misconception"] == 1
    )
    unit = data["weakest_units"][0]
    assert unit["theta"] == p.state.theta and unit["high_confidence_error_count"] == 1
    assert unit["effective_answer_count"] == "1" and unit["reasons"] == []
    assert database_state(p.engine) == before
    p.now -= timedelta(microseconds=1)
    assert signed_in.get(SUMMARY).json()["counts"]["due"] == 0


def test_summary_pending_keeps_previous_published_values(published, signed_in):
    p = published
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningControl).values(source_version=2, projection_rebuild_required=True)
        )
    before = database_state(p.engine)
    data = signed_in.get(SUMMARY).json()
    assert (
        data["pending"]
        and data["published_source_version"] == "1"
        and data["source_version"] == "2"
    )
    assert data["weakest_units"][0]["theta"] == p.state.theta
    assert database_state(p.engine) == before


def test_summary_hides_unpublished_projection(published, signed_in):
    p = published
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningControl).values(source_version=2, projection_rebuild_required=True)
        )
        connection.execute(update(LearningUnitState).values(source_version=2))
    before = database_state(p.engine)
    data = signed_in.get(SUMMARY).json()
    assert not data["projection_available"] and data["counts"] is None
    assert (
        data["new_units"]
        == data["due_units"]
        == data["weakest_units"]
        == data["misconception_units"]
        == []
    )
    assert database_state(p.engine) == before


def test_scope_block_keeps_learning_history_but_excludes_new_and_due(published, signed_in):
    p = published
    with Session(p.engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    data = signed_in.get(SUMMARY).json()
    assert data["counts"]["studied"] == data["counts"]["blocked_studied"] == 1
    assert data["counts"]["due"] == data["counts"]["new"] == 0
    assert "SCOPE_DISABLED" in data["weakest_units"][0]["reasons"]
    assert data["weakest_units"][0]["theta"] == p.state.theta


def test_missing_concept_keeps_old_state_with_fallback_title(published, signed_in):
    p = published
    apply(p.engine, document_for(revision=43, empty=True))
    data = signed_in.get(SUMMARY).json()
    unit = data["weakest_units"][0]
    assert unit["reasons"] == ["OUTSIDE_CURRENT_SCOPE"]
    assert data["counts"]["due"] == data["counts"]["new"] == 0


def test_restore_is_displayed_without_resuming_or_clearing_projection(published, signed_in):
    p = published
    prepare_restore(p.engine)
    before = database_state(p.engine)
    data = signed_in.get(SUMMARY).json()
    assert data["recovery_required"] and data["projection_available"]
    assert data["weakest_units"][0]["theta"] == p.state.theta
    assert database_state(p.engine) == before


@pytest.mark.parametrize("api,path", [(learning_api, SUMMARY), (quiz_api, HISTORY)])
def test_overview_checks_authentication_again_before_response(signed_in, monkeypatch, api, path):
    original = api.require_api_admin
    calls = []

    def revoke(request, session):
        calls.append(True)
        if len(calls) == 2:
            raise AuthError(401, "AUTH_REQUIRED", "다시 로그인해 주세요.")
        original(request, session)

    monkeypatch.setattr(api, "require_api_admin", revoke)
    assert_error(signed_in.get(path), 401, "AUTH_REQUIRED")
    assert len(calls) == 2


def test_summary_rejects_unknown_query(signed_in):
    assert_error(signed_in.get(SUMMARY + "?limit=1"), 422, "INVALID_INPUT")


def test_summary_uses_one_snapshot_when_new_projection_is_published(
    published, signed_in, monkeypatch
):
    p = published
    original = learning_api.learning_summary_view

    def concurrent_publish(session, now):
        session.get(LearningControl, 1)
        with p.engine.begin() as connection:
            connection.execute(
                update(LearningControl).values(source_version=2, published_source_version=2)
            )
            connection.execute(update(LearningUnitState).values(source_version=2, theta=0.75))
            connection.execute(update(RecipeState).values(source_version=2))
        return original(session, now)

    monkeypatch.setattr(learning_api, "learning_summary_view", concurrent_publish)
    data = signed_in.get(SUMMARY).json()
    assert data["projection_available"] and data["published_source_version"] == "1"
    assert data["weakest_units"][0]["theta"] == p.state.theta
    with Session(p.engine) as session:
        assert session.get(LearningControl, 1).published_source_version == 2


def test_summary_versions_preserve_bigint_precision(published, signed_in):
    p = published
    version = 2**53 + 1
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningControl).values(source_version=version, published_source_version=version)
        )
        connection.execute(update(LearningUnitState).values(source_version=version))
        connection.execute(update(RecipeState).values(source_version=version))
    data = signed_in.get(SUMMARY).json()
    assert data["published_source_version"] == data["source_version"] == "9007199254740993"
    assert data["projection_available"]


def test_summary_preview_is_bounded_but_counts_cover_all_units(available, monkeypatch):
    monkeypatch.setattr(learning_queries, "PREVIEW_LIMIT", 2)
    data = available.get(SUMMARY).json()
    assert data["counts"]["new"] == 5 and data["preview_limit"] == 2
    assert [row["objective"] for row in data["new_units"]] == ["ANALYZE", "APPLY"]


def test_history_newer_session_does_not_shift_cursor_page(signed_in, migrated_engine):
    seed_sessions(migrated_engine, count=3)
    first = signed_in.get(HISTORY, params={"limit": "2"}).json()
    with Session(migrated_engine) as session, session.begin():
        day, deadline = session_window(session.scalar(select(func.clock_timestamp())))
        session.add(
            DailySession(
                id=UUID(int=100),
                session_date=day + timedelta(days=1),
                deadline_at=deadline + timedelta(days=1),
            )
        )
    second = signed_in.get(HISTORY, params={"limit": "2", "cursor": first["next_cursor"]}).json()
    assert [row["id"] for row in second["items"]] == [str(UUID(int=3))]
    assert second["next_cursor"] is None
