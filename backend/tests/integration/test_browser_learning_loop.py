from copy import deepcopy
from datetime import timedelta
from time import monotonic, sleep

import pytest
from playwright.sync_api import expect
from sqlalchemy.orm import Session
from test_browser_auth import PASSWORD, browser_login, serve_browser_app
from test_browser_auth import chromium as chromium
from test_browser_quiz import fill_answer, open_quiz
from test_browser_quiz import quiz_browser as quiz_browser
from test_browser_quiz import quiz_runtime as quiz_runtime
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply

from personal_learning_app.auth import reset_password
from personal_learning_app.learning import RecipeKey, replay_learning
from personal_learning_app.learning_llm import LearningLlmError
from personal_learning_app.learning_models import LearningControl
from personal_learning_app.learning_replay_input import read_learning_observations
from personal_learning_app.recovery import prepare_restore
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery

pytestmark = pytest.mark.integration


def wait_state(p, condition):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        # 게시 전후의 control과 projection이 서로 다른 snapshot에 섞이지 않게 합니다.
        state = database_state(p.engine.execution_options(isolation_level="REPEATABLE READ"))
        if condition(state):
            return state
        sleep(0.05)
    pytest.fail("학습 작업이 제한 시간 안에 수렴하지 않았습니다.")


def answer_cards(p, order=(0, 1, 2, 3), *, wrong_first=False):
    for index in order:
        p.page.locator(".steps button").nth(index).click()
        card = p.page.locator("article").nth(index)
        fill_answer(card, choice="B" if wrong_first and index == 0 else "A", confidence=4)
        card.get_by_role("button", name="답변 제출", exact=True).click()
        expect(card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible(
            timeout=10000
        )


def published(p, count):
    return wait_state(
        p,
        lambda s: (
            s["learning_control"][0]["source_version"] == count
            and s["learning_control"][0]["published_source_version"] == count
            and not s["learning_control"][0]["projection_rebuild_required"]
        ),
    )


def assert_projection(p, state):
    # 원래 접수 순서로 계산한 기준 결과와 실제 게시 값을 비교합니다. 계산식 단위 검증은 별도입니다.
    with Session(p.engine) as session, session.begin():
        control = session.get(LearningControl, 1)
        observations = read_learning_observations(session, control.source_version)
    expected = replay_learning(observations)
    units = {
        u["id"]: (u["vault_id"], u["concept_id"], u["objective"]) for u in state["learning_units"]
    }
    actual = {units[s["unit_id"]]: s for s in state["learning_unit_states"]}
    assert len(actual) == len(expected.units)
    for unit in expected.units:
        row = actual[(unit.unit.vault_id, unit.unit.concept_id, unit.unit.objective)]
        for name in (
            "theta",
            "effective_answer_count",
            "interval_days",
            "next_review_at",
            "high_confidence_error_count",
        ):
            assert row[name] == getattr(unit, name)
    recipes = {
        r["id"]: RecipeKey.model_validate({name: r[name] for name in RecipeKey.model_fields})
        for r in state["generation_recipes"]
    }
    assert {
        recipes[s["recipe_id"]]: (s["calibration_offset"], s["effective_answer_count"])
        for s in state["recipe_states"]
    } == {s.recipe: (s.calibration_offset, s.effective_answer_count) for s in expected.recipes}
    return expected


def test_multiple_days_feed_due_selection_and_history_without_duplicate_effects(quiz_browser):
    p = quiz_browser
    page = open_quiz(p)
    answer_cards(p, wrong_first=True)
    first = published(p, 4)
    first_projection = assert_projection(p, first)
    assert sum(s["incorrect_count"] for s in first["learning_unit_states"]) == 1
    original_responses = first["responses"]
    p.now += timedelta(days=1, minutes=1)
    page.goto("/learning")
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 4 · 입력 버전 4", exact=True)).to_be_visible()
    summary = page.request.get(p.origin + "/api/v1/learning/summary").json()
    assert summary["counts"]["due"] >= 1
    before = database_state(p.engine)
    page.reload()
    assert database_state(p.engine) == before
    open_quiz(p, login=False)
    second = database_state(p.engine)
    job = next(j for j in second["quiz_generation_jobs"] if j["session_id"] == p.daily_id)
    audit = job["input_snapshot"]["selection"]
    assert audit["source_version"] == 4
    assert {
        RecipeKey.model_validate(s["recipe"]): s["calibration_offset"]
        for s in audit["recipe_offsets"]
    } == {s.recipe: s.calibration_offset for s in first_projection.recipes}
    due = {
        c["unit"]["objective"]
        for c in audit["candidates"]
        if c["bucket"] == "DUE" and not c["reasons"]
    }
    choices = [c["unit"]["objective"] for c in audit["choices"]]
    assert due and due <= set(choices) and choices[0] in due
    answer_cards(p)
    final = published(p, 8)
    assert_projection(p, final)
    assert all(r in final["responses"] for r in original_responses)
    assert (
        len(final["responses"])
        == len(final["grading_outcomes"])
        == len(final["learning_events"])
        == 8
    )
    assert sum(s["effective_answer_count"] for s in final["learning_unit_states"]) == 8
    page.goto("/history")
    expect(page.locator("article")).to_have_count(2)
    page.goto("/learning")
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 8 · 입력 버전 8", exact=True)).to_be_visible()
    assert len(p.generations) == 2 and len(p.submissions) == 8
    assert len([c for c in p.llm.calls if c[0] == "SUBJECTIVE_GRADING"]) == 2


def test_retry_survives_shutdown_restore_full_resume_and_next_day_browser(quiz_runtime, chromium):
    p = quiz_runtime
    p.grading_error = LearningLlmError("TIMEOUT", retry_after_seconds=60)
    with chromium.new_context() as context:
        with serve_browser_app(
            p.settings, learning_llm=p.llm, scripted_generation_allowed=True
        ) as (p.origin, p.app):
            p.page = context.new_page()
            p.page.goto(p.origin + "/today")
            browser_login(p.page)
            p.page.get_by_role("link", name="문제 풀기", exact=True).click(timeout=15000)
            expect(p.page.locator("article")).to_have_count(4)
            # 가장 먼저 수락한 주관식이 마지막에 채점되도록 합니다.
            answer_cards(p, order=(3, 0, 1, 2))
            saved = wait_state(
                p,
                lambda s: (
                    len(s["grading_attempts"]) == 1
                    and s["grading_attempts"][0]["status"] == "FAILED"
                    and len(s["grading_outcomes"]) == 3
                ),
            )
        saved = database_state(p.engine)
        original_attempt = saved["grading_attempts"][0]
        original_job = saved["grading_jobs"][0]
        assert (
            original_job["status"] == "RETRY_WAIT"
            and original_job["next_run_at"] == original_attempt["retry_not_before"]
        )
        p.now += timedelta(days=1)
        prepare_restore(p.engine)
        reset_password(p.engine, PASSWORD)
        value = deepcopy(p.document)
        value.update(manifest_id="knowledge-r43", export_revision=43)
        apply(p.engine, value)
        calls = p.llm.calls
        plan = plan_recovery(p.engine, p.settings, p.llm, True)
        assert next(d for d in plan.decisions if d.kind == "GRADING").action == "RESUME"
        resume_recovery(p.engine, plan, p.settings, p.llm, True)
        assert p.llm.calls == calls
        resumed = database_state(p.engine)
        assert resumed["responses"] == saved["responses"]
        assert resumed["grading_attempts"] == saved["grading_attempts"]
        assert resumed["grading_jobs"][0]["next_run_at"] == original_job["next_run_at"]
        p.grading_error = None
        daily_id = saved["daily_sessions"][0]["id"]
        with serve_browser_app(
            p.settings, learning_llm=p.llm, scripted_generation_allowed=True
        ) as (p.origin, p.app):
            p.page.goto(p.origin + f"/quiz/{daily_id}/result")
            browser_login(p.page)
            expect(p.page.get_by_text("5 / 6점", exact=True)).to_be_visible(timeout=15000)
            expect(p.page.get_by_text("학습 반영 완료", exact=True)).to_have_count(4, timeout=15000)
            final = published(p, 4)
            assert_projection(p, final)
            assert final["responses"] == saved["responses"]
            assert (
                original_attempt in final["grading_attempts"]
                and len(final["grading_attempts"]) == 2
            )
            assert final["grading_jobs"][0]["id"] == original_job["id"]
            assert final["grading_jobs"][0]["input_snapshot"] == original_job["input_snapshot"]
            assert [
                e["receipt_seq"]
                for e in sorted(final["learning_events"], key=lambda e: e["source_version"])
            ] == [2, 3, 4, 1]
            assert p.page.request.get(p.origin + "/api/v1/quiz/today").json()["session"] is None
            p.page.goto(p.origin + "/history")
            expect(p.page.locator("article")).to_have_count(1)
            assert len(database_state(p.engine)["daily_sessions"]) == 1
            assert len([c for c in p.llm.calls if c[0] == "QUIZ_GENERATION"]) == 1


@pytest.mark.parametrize("after_midnight", [False, True])
def test_midnight_and_withdrawal_keep_original_score_and_exclude_effect(
    quiz_browser, after_midnight
):
    p = quiz_browser
    page = open_quiz(p)
    answer_cards(p, order=(0,))
    first = published(p, 1)
    outcome = first["grading_outcomes"][0]
    deadline = first["daily_sessions"][0]["deadline_at"]
    # 실제 대기 없이 준비에 2분이 걸린 경우의 시각 이동도 검증합니다.
    p.clock_started -= 120
    p.set_now(
        deadline + timedelta(minutes=1) if after_midnight else deadline - timedelta(minutes=1)
    )
    value = deepcopy(p.document)
    value.update(manifest_id="knowledge-r43", export_revision=43)
    value["claims"][0]["verification"].update(
        status="OUTDATED", revision=2, record_id="verification:demo:withdrawn:2"
    )
    apply(p.engine, value)
    invalidated = database_state(p.engine)
    assert all(
        (item["invalidated_at"] >= deadline) == after_midnight for item in invalidated["quiz_items"]
    )
    p.set_now(deadline + timedelta(minutes=2))
    final = published(p, 2)
    assert_projection(p, final)
    assert final["grading_outcomes"] == first["grading_outcomes"] and outcome["score"] == 1
    assert final["responses"] == first["responses"]
    assert not final["learning_unit_states"] and not final["recipe_states"]
    assert [
        e["event_type"] for e in sorted(final["learning_events"], key=lambda e: e["source_version"])
    ] == ["GRADED", "EXCLUDED"]
    result = page.request.get(p.origin + f"/api/v1/quiz/sessions/{p.daily_id}/result").json()
    assert result["progress"] == ("ABANDONED" if after_midnight else "NO_VALID_ITEMS")
    assert result["total_score"] is None
    before = database_state(p.engine)
    page.goto("/history")
    expect(page.locator("article")).to_have_count(1)
    page.goto("/learning")
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 2 · 입력 버전 2", exact=True)).to_be_visible()
    assert database_state(p.engine) == before
    assert len(p.generations) == 1 and len(p.submissions) == 1
