from copy import deepcopy
from datetime import timedelta
from uuid import UUID

import pytest
from playwright.sync_api import expect
from sqlalchemy import insert, update
from sqlalchemy.orm import Session
from test_browser_auth import PASSWORD, browser_login
from test_browser_auth import chromium as chromium
from test_browser_quiz import fill_answer, open_quiz
from test_browser_quiz import quiz_browser as quiz_browser
from test_browser_quiz import quiz_runtime as quiz_runtime
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply

from personal_learning_app import learning_worker
from personal_learning_app.auth import reset_password
from personal_learning_app.learning_models import DailySession, LearningControl, LearningUnitState
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


def test_guide_navigation_reloads_and_returns_without_generation(quiz_browser):
    p, page = quiz_browser, quiz_browser.page
    page.goto("/history")
    browser_login(page)
    page.get_by_role("link", name="사용 가이드").click()
    expect(page.get_by_role("heading", name="사용 가이드")).to_be_focused()
    expect(page.get_by_role("link", name="사용 가이드")).to_have_attribute("aria-current", "page")
    page.go_back()
    expect(page.get_by_role("heading", name="학습 이력")).to_be_focused()
    page.go_forward()
    page.set_viewport_size({"width": 360, "height": 700})
    page.reload()
    expect(page.get_by_role("button", name="메뉴 열기")).to_be_visible()
    expect(page.get_by_text("내 계정")).not_to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="메뉴 열기").click()
    page.get_by_text("내 계정").click()
    page.get_by_role("button", name="로그아웃").click()
    expect(page.get_by_role("link", name="로그인 화면으로 이동")).to_be_visible()
    assert not p.generations and not p.submissions and p.llm.calls == ()


def test_history_and_summary_navigation_never_start_generation(quiz_browser):
    p = quiz_browser
    page = p.page
    page.goto("/history")
    browser_login(page)
    expect(page.get_by_text("아직 학습 이력이 없습니다.", exact=True)).to_be_visible()
    page.get_by_role("link", name="학습 현황", exact=True).click()
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 0 · 입력 버전 0", exact=True)).to_be_visible()
    expect(
        page.get_by_role("region", name="새로 출제할 수 있는 내용", exact=True).locator("li")
    ).to_have_count(5)
    page.reload()
    expect(page.get_by_role("heading", name="학습 현황", exact=True)).to_be_visible()
    assert len(p.generations) == 0 and p.llm.calls == ()
    page.get_by_role("link", name="오늘의 학습", exact=True).click()
    page.get_by_role("link", name="문제 풀기", exact=True).click(timeout=15000)
    card = page.locator("article").first
    fill_answer(card, choice="B", confidence=4)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.get_by_text("학습 반영 완료", exact=True)).to_be_visible(timeout=15000)
    page.get_by_role("link", name="학습 현황", exact=True).click()
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 1 · 입력 버전 1", exact=True)).to_be_visible()
    expect(
        page.get_by_role("region", name="맞다고 확신했지만 틀린 내용").get_by_text(
            "최근 확신했던 오답 1개"
        )
    ).to_be_visible()
    page.get_by_role("link", name="학습 이력", exact=True).click()
    expect(page.locator("article")).to_have_count(1)
    page.get_by_role("link", name="결과 보기").click()
    expect(page.get_by_text("0 / 1점", exact=True)).to_be_visible()
    assert len(p.generations) == 1 and len(p.submissions) == 1


def test_history_cursor_survives_reload_back_forward_and_new_tab(quiz_browser):
    p = quiz_browser
    day, deadline = session_window(p.now)
    with Session(p.engine) as session, session.begin():
        session.execute(
            insert(DailySession),
            [
                dict(
                    id=UUID(int=i + 1),
                    session_date=day - timedelta(days=i),
                    deadline_at=deadline - timedelta(days=i),
                )
                for i in range(23)
            ],
        )
    page = p.page
    page.goto("/history?limit=2")
    browser_login(page)
    expect(page.locator("article")).to_have_count(2)
    expect(page.locator("article h2").first).to_have_text(day.isoformat())
    page.get_by_role("button", name="이전 이력 보기", exact=True).click()
    expect(page.locator("article h2").first).to_have_text((day - timedelta(days=2)).isoformat())
    second_url = page.url
    assert "cursor=" in second_url
    page.reload()
    expect(page.locator("article h2").first).to_have_text((day - timedelta(days=2)).isoformat())
    page.go_back()
    expect(page.locator("article h2").first).to_have_text(day.isoformat())
    page.go_forward()
    expect(page.locator("article h2").first).to_have_text((day - timedelta(days=2)).isoformat())
    second = p.context.new_page()
    second.goto(second_url)
    expect(second.locator("article h2").first).to_have_text((day - timedelta(days=2)).isoformat())
    page.goto("/history?cursor=invalid")
    expect(page.get_by_role("alert")).to_contain_text("요청 내용을 확인해 주세요.")
    page.get_by_role("link", name="최신 이력으로 이동", exact=True).click()
    expect(page.locator("article")).to_have_count(20)
    assert not p.generations and not p.submissions and p.llm.calls == ()


def test_summary_pending_unpublished_and_recovery_are_explicit(quiz_browser):
    p = quiz_browser
    page = open_quiz(p)
    card = page.locator("article").first
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.get_by_text("학습 반영 완료", exact=True)).to_be_visible(timeout=15000)
    page.get_by_role("link", name="학습 현황", exact=True).click()
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 1 · 입력 버전 1", exact=True)).to_be_visible()
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningControl).values(source_version=2, projection_rebuild_required=True)
        )
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_text("학습 상태 계산 중입니다.", exact=False)).to_be_visible()
    expect(page.get_by_role("region", name="숙련도가 낮은 순서").locator("li")).to_have_count(1)
    with p.engine.begin() as connection:
        connection.execute(update(LearningUnitState).values(source_version=2))
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(
        page.get_by_text("게시된 계산 버전을 확인하지 못해 수치를 표시하지 않습니다.")
    ).to_be_visible()
    expect(page.get_by_role("region", name="숙련도가 낮은 순서")).not_to_be_visible()
    prepare_restore(p.engine)
    before = database_state(p.engine)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_text("복원 확인 대기 중입니다.", exact=False)).to_be_visible()
    assert database_state(p.engine) == before
    assert len(p.generations) == 1 and len(p.submissions) == 1


def test_overview_mobile_text_is_safe_and_revoked_auth_removes_data(quiz_browser):
    p = quiz_browser
    value = deepcopy(p.document)
    value.update(manifest_id="knowledge-r43", export_revision=43)
    title = '<img src=x onerror="window.executed=true">' + "긴제목" * 30
    value["concepts"][0]["title"] = title
    apply(p.engine, value)
    page = p.page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/learning")
    browser_login(page)
    expect(page.get_by_role("region", name="새로 출제할 수 있는 내용").locator("li")).to_have_count(
        5
    )
    assert page.locator("img").count() == 0
    assert page.evaluate("window.executed === undefined")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    menu = page.get_by_role("button", name="메뉴 열기")
    menu.focus()
    page.keyboard.press("Enter")
    expect(page.get_by_role("button", name="메뉴 닫기")).to_be_focused()
    page.keyboard.press("Escape")
    expect(menu).to_be_focused()
    menu.click()
    page.get_by_role("link", name="학습 이력", exact=True).focus()
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", name="학습 이력", exact=True)).to_be_focused()
    expect(page.get_by_role("dialog")).to_have_count(0)
    menu.click()
    page.get_by_role("link", name="학습 현황", exact=True).click()
    reset_password(p.engine, PASSWORD + "-replacement")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
    assert title not in page.content()
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    assert not p.generations and not p.submissions and p.llm.calls == ()


def test_summary_converges_after_deferred_replay(quiz_browser, monkeypatch):
    p = quiz_browser
    publish = learning_worker._publish_replay
    attempts = []

    def conflict_once(engine, calculation):
        attempts.append(True)
        if len(attempts) == 1:
            raise QuizStorageError("REPLAY_INPUT_CHANGED")
        return publish(engine, calculation)

    monkeypatch.setattr(learning_worker, "_publish_replay", conflict_once)
    page = open_quiz(p)
    card = page.locator("article").first
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.locator(".answer-result")).to_be_visible(timeout=10000)
    page.get_by_role("link", name="학습 현황", exact=True).click()
    expect(page.get_by_text("학습 상태 계산 중입니다.", exact=False)).to_be_visible()
    page.get_by_text("계산 기준과 버전").click()
    expect(page.get_by_text("게시 버전 1 · 입력 버전 1", exact=True)).to_be_visible(timeout=15000)
    assert len(attempts) == 2
    state = database_state(p.engine)
    assert (
        len(state["responses"])
        == len(state["grading_outcomes"])
        == len(state["learning_events"])
        == 1
    )
    assert len(p.generations) == len(p.submissions) == 1


def test_context_help_matches_screens_without_posting(quiz_browser):
    p, page = quiz_browser, quiz_browser.page
    page.goto("/help")
    page.get_by_role("link", name="자료 동기화 열기").click()
    browser_login(page)
    posts = []
    p.context.on("request", lambda req: posts.append(req.url) if req.method != "GET" else None)
    for screen, topic in [
        ("/knowledge/sync", "sync"),
        ("/knowledge/issues", "review"),
        ("/settings/llm", "models"),
        ("/settings/usage", "usage"),
        ("/history", "results"),
        ("/learning", "results"),
    ]:
        page.goto(screen)
        link = page.get_by_role("link", name="이 화면 도움말 (새 탭)")
        expect(link).to_have_attribute("href", f"/help?topic={topic}")
        with page.expect_popup() as popup:
            link.click()
        guide = popup.value
        expect(guide.locator("main.learning-shell #guide-" + topic)).to_be_focused()
        expect(guide.locator("#guide-" + topic)).to_be_in_viewport()
        guide.close()
    assert not posts and not p.generations and not p.submissions and not p.llm.calls


def test_guide_preserves_quiz_input(quiz_browser):
    p = quiz_browser
    page = open_quiz(p)
    card = page.locator("article").first
    fill_answer(card)
    with page.expect_popup() as popup:
        page.get_by_role("link", name="이 화면 도움말 (새 탭)").click()
    guide = popup.value
    expect(guide.locator("main.learning-shell #guide-today")).to_be_focused()
    guide.get_by_role("button", name="문제 해결하기").click()
    expect(guide.locator("#guide-trouble")).to_be_focused()
    guide.close()
    expect(card.get_by_role("radio", name="3 · 대체로 확신")).to_be_checked()
    expect(card.get_by_role("button", name="답변 제출")).to_be_enabled()
    assert len(p.generations) == 1 and not p.submissions
