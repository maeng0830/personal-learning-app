import asyncio
import importlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace

import pytest
from learning_llm_helpers import generated_item, generation_response, grading_response
from playwright.sync_api import expect
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_browser_auth import PASSWORD, browser_login, browser_logout, serve_browser_app
from test_browser_auth import chromium as chromium
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for, register

from personal_learning_app.auth import initialize_admin, reset_password
from personal_learning_app.db import Database
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient, ScriptedStep
from personal_learning_app.learning_models import DailySession
from personal_learning_app.learning_worker import LearningWorker
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_today import generate_today
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def quiz_runtime(database_settings, migrated_engine, monkeypatch):
    p = SimpleNamespace(
        engine=migrated_engine,
        settings=database_settings,
        grading="GRADED",
        grading_error=None,
        reject_slot=None,
        first_item_overrides={},
    )
    with Session(p.engine) as session:
        p.now = session_window(session.scalar(select(func.clock_timestamp())))[1] - timedelta(
            hours=12
        )
    # 날짜는 고정하고 경과 시간은 진행시켜 worker의 backoff/lease도 실제처럼 흐르게 합니다.
    p.clock_started = monotonic()

    def now(_):
        return p.now + timedelta(seconds=monotonic() - p.clock_started)

    def set_now(value):
        # 누적 경과 시간을 상쇄해 지정한 시각부터 다시 진행합니다.
        p.now = value - timedelta(seconds=monotonic() - p.clock_started)

    p.set_now = set_now

    for name in (
        "recovery_jobs",
        "quiz_invalidation",
        "quiz_storage",
        "quiz_today",
        "quiz_answers",
        "quiz_item_storage",
        "quiz_response_storage",
        "quiz_grading_storage",
        "quiz_outcome_storage",
        "quiz_grading_execution",
        "quiz_generation_execution",
        "quiz_generation_service",
        "quiz_generation_requests",
        "quiz_generation_retry",
        "quiz_generation_finalization",
        "learning_worker",
        "learning_replay_storage",
        "learning_replay_input",
        "learning_replay_publication",
        "api.quiz",
        "api.learning",
    ):
        module = importlib.import_module(f"personal_learning_app.{name}")
        monkeypatch.setattr(module, "_now", now)
    register(p.engine)
    p.document = document_for()
    p.document["concepts"][0]["learning_objectives"] = [
        "RECALL",
        "UNDERSTAND",
        "COMPARE",
        "APPLY",
        "ANALYZE",
    ]
    apply(p.engine, p.document)
    initialize_admin(p.engine, PASSWORD)
    client = ScriptedLearningLlmClient([])
    generate, grade = client.generate_quiz, client.grade_subjective

    async def generate_answer(request):
        items = []
        for slot in request.slots:
            item = generated_item(
                slot.slot_no,
                subjective=slot.recipe.format == "SUBJECTIVE",
                question=(
                    f"{session_window(now(None))[0]} 가상 {slot.slot_no}번 질문입니다. "
                    f"{slot.unit.objective}"
                ),
            )
            if slot.slot_no == 1:
                item.update(p.first_item_overrides)
            item["claim_ids"] = [c.claim.claim_id for c in slot.claims]
            if p.reject_slot == "all" or slot.slot_no == p.reject_slot:
                item["question"] = ""
            items.append(item)
        client._steps.append(
            ScriptedStep(request.request_id, request.purpose, response=generation_response(*items))
        )
        return await generate(request)

    async def grade_answer(request):
        raw = (
            b"invalid JSON"
            if p.grading == "FAILED"
            else grading_response(uncertain=p.grading == "UNCERTAIN")
        )
        client._steps.append(
            ScriptedStep(
                request.request_id,
                request.purpose,
                response=raw if p.grading_error is None else None,
                error=p.grading_error,
            )
        )
        return await grade(request)

    monkeypatch.setattr(client, "generate_quiz", generate_answer)
    monkeypatch.setattr(client, "grade_subjective", grade_answer)
    p.llm = client
    return p


async def publish_quiz(p):
    with Session(p.engine) as session, session.begin():
        today, _ = generate_today(session, p.settings, p.llm, True)
    database = Database(p.settings)
    try:
        worker = LearningWorker(database, p.settings, learning_llm=p.llm, budget_allowed=True)
        # 앱의 백그라운드 worker가 시작되기 전에 같은 생성 경로를 순서대로 실행합니다.
        for step in ("요청 등록", "대역 호출과 공개"):
            if await worker.run_once():
                pytest.fail(f"퀴즈 준비 중 {step} 단계가 실패했습니다.")
    finally:
        database.engine.dispose()
    assert [purpose for purpose, _ in p.llm.calls] == ["QUIZ_GENERATION"]
    with Session(p.engine) as session:
        daily = session.get(DailySession, today["session"]["id"])
        assert daily.generation_status == "READY" and daily.published_at is not None


@pytest.fixture
def published_quiz(quiz_runtime, chromium):
    # 동기 Playwright가 사용하는 이벤트 루프와 분리합니다.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, publish_quiz(quiz_runtime)).result()
    yield from serve_quiz_browser(quiz_runtime, chromium)


@pytest.fixture
def quiz_browser(quiz_runtime, chromium):
    yield from serve_quiz_browser(quiz_runtime, chromium)


def serve_quiz_browser(p, chromium):
    with serve_browser_app(p.settings, learning_llm=p.llm, scripted_generation_allowed=True) as (
        origin,
        app,
    ):
        p.origin, p.app = origin, app
        context = chromium.new_context(base_url=origin)
        p.context = context
        p.page = context.new_page()
        p.generations, p.submissions = [], []

        def record(request):
            if request.method == "POST":
                if request.url.endswith("/quiz/today/generate"):
                    p.generations.append(request.url)
                elif request.url.endswith("/answers"):
                    p.submissions.append(request.post_data_json)

        context.on("request", record)
        try:
            yield p
        finally:
            context.close()


def open_quiz(p, *, login=True):
    p.page.goto("/today")
    if login:
        browser_login(p.page)
    expect(p.page.get_by_role("link", name="문제 풀기", exact=True)).to_be_visible(timeout=15000)
    p.page.get_by_role("link", name="문제 풀기", exact=True).click()
    expect(p.page.locator("article")).to_have_count(4)
    with Session(p.engine) as session:
        p.daily_id = session.scalar(
            select(DailySession.id).where(DailySession.session_date == session_window(p.now)[0])
        )
    return p.page


def fill_answer(card, *, choice="A", confidence=3):
    if card.get_by_role("textbox").count():
        card.get_by_role("textbox").fill("가상의 주관식 답변입니다.")
    else:
        card.get_by_role("radio", name=f"{choice}. 개발용 보기 {choice}", exact=True).check()
    card.get_by_role(
        "radio",
        name=f"{confidence} · "
        + ["많이 불확실", "조금 불확실", "대체로 확신", "매우 확신"][confidence - 1],
    ).check()


def test_readable_question_and_solution_keep_original_choice_ids(quiz_browser):
    p = quiz_browser
    p.page.set_viewport_size({"width": 390, "height": 844})
    command = "demo --name=" + "a" * 96
    p.first_item_overrides = {
        "question": (
            f"다음 `demo` 명령을 확인하세요.\n```sh\n{command}\n```\n"
            "1. 첫 조건을 확인하세요.\n2. <img src=x>를 그대로 읽으세요."
        ),
        "choices": [{"choice_id": f"s1-{n}", "text": f"보기 {n}"} for n in (4, 3, 2, 1)],
        "correct_choice_id": "s1-3",
        "explanation": "주어진 조건에서 `demo`가 적용됩니다.",
    }
    page = open_quiz(p)
    card = page.locator("article").first
    expect(card.get_by_role("heading", name="1번 · 객관식")).to_be_visible()
    expect(card.locator("pre code")).to_have_text(command)
    expect(card.locator("p code")).to_have_text("demo")
    expect(card.locator("img")).to_have_count(0)
    expect(card.get_by_text("<img src=x>", exact=False)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    card.get_by_role("radio", name="A. 보기 4", exact=True).check()
    card.get_by_role("radio", name="3 · 대체로 확신", exact=True).check()
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.locator("dd").first).to_have_text("A. 보기 4")
    expect(card.get_by_text("정답 보기: B. 보기 3", exact=True)).to_be_visible()
    expect(card.get_by_text("주어진 조건에서", exact=False)).to_have_count(1)
    expect(card.locator(".quiz-explanation code")).to_have_text("demo")
    expect(card).not_to_contain_text("s1-")
    assert p.submissions[0]["answer"]["choice_id"] == "s1-4"


def test_browser_generation_answers_results_and_reconnect(quiz_browser):
    p = quiz_browser
    page = open_quiz(p)
    assert len(p.generations) == 1
    assert "정답 예시" not in page.content() and "correct_choice_id" not in page.content()
    assert page.get_by_role("heading", name="해설").count() == 0
    assert page.get_by_text("학습 근거", exact=True).count() == 0
    for index in range(4):
        if index:
            page.get_by_role("button", name="다음 문제").click()
        expect(page.locator("article:visible")).to_have_count(1)
        card = page.locator("article").nth(index)
        fill_answer(card)
        card.get_by_role("button", name="답변 제출", exact=True).click()
        expect(card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible(
            timeout=10000
        )
    page.get_by_role("link", name="결과 모아 보기").click()
    expect(page.get_by_text("5 / 6점", exact=True)).to_be_visible(timeout=15000)
    expect(page.get_by_text("학습 반영 완료", exact=True)).to_have_count(4, timeout=15000)
    assert len(p.generations) == 1 and len(p.submissions) == 4
    page.reload()
    expect(page.get_by_role("heading", name="학습 결과", exact=True)).to_be_visible()
    expect(page.get_by_text("5 / 6점", exact=True)).to_be_visible()
    state = database_state(p.engine)
    assert (
        len(state["responses"])
        == len(state["grading_outcomes"])
        == len(state["learning_events"])
        == 4
    )
    assert len(state["grading_attempts"]) == 1
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    second = p.context.new_page()
    second.goto(f"/quiz/{p.daily_id}/result")
    expect(second.get_by_text("5 / 6점", exact=True)).to_be_visible()
    assert len(p.generations) == 1 and len(p.submissions) == 4


def test_focus_poll_and_date_change_never_start_generation(quiz_browser):
    p = quiz_browser
    page = open_quiz(p)
    page.get_by_role("link", name="오늘 화면", exact=True).click()
    expect(page.get_by_role("heading", name="오늘의 학습", exact=True)).to_be_visible()
    expect(page.locator('section[aria-labelledby="today-heading"]')).to_have_attribute(
        "aria-busy", "false"
    )
    assert len(p.generations) == 1
    p.now += timedelta(days=1)
    with page.expect_response(
        lambda r: r.url.endswith("/api/v1/quiz/today") and r.request.method == "GET"
    ):
        page.evaluate(
            "window.dispatchEvent(new Event('focus')); "
            "document.dispatchEvent(new Event('visibilitychange'))"
        )
    expect(
        page.get_by_text("날짜가 바뀌었습니다. 오늘 화면을 다시 열어 새 학습을 시작해 주세요.")
    ).to_be_visible()
    assert len(p.generations) == 1
    page.get_by_role("button", name="문제 준비 시작", exact=True).click()
    expect(page.get_by_role("link", name="문제 풀기", exact=True)).to_be_visible(timeout=15000)
    assert len(p.generations) == 2


@pytest.mark.parametrize("committed", [False, True])
def test_uncertain_submission_freezes_input_and_preserves_one_effect(published_quiz, committed):
    p = published_quiz
    page = open_quiz(p)
    attempts = []

    def flaky(route):
        attempts.append(route.request.post_data_json)
        if len(attempts) == 1:
            if committed:
                assert route.fetch().status == 201
            route.abort()
        else:
            route.continue_()

    page.route("**/api/v1/quiz/items/*/answers", flaky)
    card = page.locator("article").first
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    if not committed:
        retry = card.get_by_role("button", name="같은 답변 다시 보내기", exact=True)
        expect(retry).to_be_visible()
        expect(card.get_by_role("radio").first).to_be_disabled()
        retry.click()
    expect(card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible(
        timeout=10000
    )
    assert len(database_state(p.engine)["responses"]) == 1
    assert len(attempts) == (1 if committed else 2)
    if not committed:
        assert attempts[0] == attempts[1]
    page.reload()
    expect(page.locator(".steps button").nth(1)).to_have_attribute("aria-current", "step")
    page.locator(".steps button").first.click()
    expect(
        page.locator("article").first.locator(".answer-result").get_by_text("내 답변", exact=True)
    ).to_be_visible()
    assert len(database_state(p.engine)["responses"]) == 1


def test_two_tabs_conflicting_submissions_show_saved_server_answer(published_quiz):
    p = published_quiz
    page = open_quiz(p)
    second = p.context.new_page()
    second.goto(f"/quiz/{p.daily_id}")
    expect(second.locator("article")).to_have_count(4)
    held = []

    def both(route):
        held.append(route)
        if len(held) == 2:
            for pending in held:
                pending.continue_()

    p.context.route("**/api/v1/quiz/items/*/answers", both)
    first_card, other_card = page.locator("article").first, second.locator("article").first
    fill_answer(first_card)
    fill_answer(other_card, choice="B")
    first_card.get_by_role("button", name="답변 제출", exact=True).click()
    other_card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(first_card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible(
        timeout=10000
    )
    expect(other_card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible(
        timeout=10000
    )
    state = database_state(p.engine)
    assert (
        len(state["responses"])
        == len(state["grading_outcomes"])
        == len(state["learning_events"])
        == 1
    )
    saved = state["responses"][0]["answer"]["choice_id"]
    for card in (first_card, other_card):
        expect(card.locator("dd").first).to_have_text(f"{saved}. 개발용 보기 {saved}")


def test_permanent_invalidation_hides_question_and_result(published_quiz):
    p = published_quiz
    page = open_quiz(p)
    card = page.locator("article").first
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.get_by_text("정답 보기: A. 개발용 보기 A", exact=True)).to_be_visible(timeout=10000)
    page.get_by_role("link", name="결과 모아 보기", exact=True).click()
    expect(page.get_by_text("1 / 1점", exact=True)).to_be_visible()
    card = page.locator("article").first
    item_id = database_state(p.engine)["responses"][0]["item_id"]
    item_path = f"/api/v1/quiz/items/{item_id}/result"
    summary_path = f"/api/v1/quiz/sessions/{p.daily_id}/result"
    old_item = page.request.get(p.origin + item_path).json()
    old_summary = page.request.get(p.origin + summary_path).json()
    page.route("**" + item_path, lambda route: route.fulfill(json=old_item))
    page.route("**" + summary_path, lambda route: route.fulfill(json=old_summary))
    value = deepcopy(p.document)
    value.update(manifest_id="knowledge-r43", export_revision=43)
    value["claims"][0]["verification"].update(
        status="OUTDATED", revision=2, record_id="verification:demo:withdrawn:2"
    )
    apply(p.engine, value)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("article h2").filter(has_text="현재 사용할 수 없는 문제")).to_have_count(
        4, timeout=10000
    )
    expect(card.get_by_text("정답 보기:")).not_to_be_visible(timeout=10000)
    expect(card.locator("dd").first).to_have_text("A")
    expect(card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible()
    expect(page.get_by_text("1 / 1점", exact=True)).not_to_be_visible()
    expect(page.get_by_text("최신 결과를 확인하고 있습니다.", exact=True)).to_be_visible()
    assert len(p.submissions) == 1


def test_item_invalidation_precedes_list_and_summary(published_quiz):
    p = published_quiz
    page = open_quiz(p)
    card = page.locator("article").first
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.get_by_text("정답 보기: A. 개발용 보기 A", exact=True)).to_be_visible(timeout=10000)
    page.get_by_role("link", name="결과 모아 보기", exact=True).click()
    expect(page.get_by_text("1 / 1점", exact=True)).to_be_visible()
    list_path = f"/api/v1/quiz/sessions/{p.daily_id}"
    summary_path = list_path + "/result"
    old_list = page.request.get(p.origin + list_path).json()
    old_summary = page.request.get(p.origin + summary_path).json()
    page.route("**" + list_path, lambda route: route.fulfill(json=old_list))
    page.route("**" + summary_path, lambda route: route.fulfill(json=old_summary))
    value = deepcopy(p.document)
    value.update(manifest_id="knowledge-r43", export_revision=43)
    value["claims"][0]["verification"].update(
        status="OUTDATED", revision=2, record_id="verification:demo:withdrawn:2"
    )
    apply(p.engine, value)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    card = page.locator("article").first
    expect(card.get_by_role("heading", name="현재 사용할 수 없는 문제", exact=True)).to_be_visible(
        timeout=10000
    )
    expect(card.get_by_text("정답 보기:")).not_to_be_visible()
    expect(card.locator("dd").first).to_have_text("A")
    expect(card.locator(".answer-result").get_by_text("내 답변", exact=True)).to_be_visible()
    expect(page.get_by_text("1 / 1점", exact=True)).not_to_be_visible()
    expect(page.get_by_text("최신 결과를 확인하고 있습니다.", exact=True)).to_be_visible()
    # 목록·요약이 갱신되면 제외 후 집계를 다시 표시합니다.
    page.unroute("**" + list_path)
    page.unroute("**" + summary_path)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_text("합산할 채점 점수가 없습니다.", exact=True)).to_be_visible(
        timeout=10000
    )
    assert len(p.submissions) == 1


@pytest.mark.parametrize("renewal", ["logout_login", "session_rotation"])
def test_late_answer_unauthorized_cannot_expire_new_login(published_quiz, renewal):
    p = published_quiz
    page = open_quiz(p)
    page.locator(".steps button").last.click()
    page.locator("article").last.get_by_role("textbox").fill("이전 인증의 초안입니다.")
    page.evaluate("""() => {
      const original = window.fetch;
      let held = false;
      window.fetch = (...args) => {
        if (!held && String(args[0]).endsWith('/answers')) {
          held = true;
          return new Promise(resolve => { window.releaseOldAnswer = () => resolve(
            new Response(JSON.stringify({error: {code: 'AUTH_REQUIRED'}}), {status: 401})
          ); });
        }
        return original(...args);
      };
    }""")
    page.locator(".steps button").first.click()
    card = page.locator("article").first
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    page.wait_for_function("typeof window.releaseOldAnswer === 'function'")
    if renewal == "logout_login":
        browser_logout(page)
        expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
        browser_login(page)
    else:
        response = page.request.post(
            p.origin + "/api/v1/auth/login",
            data={"password": PASSWORD},
            headers={"Origin": p.origin},
        )
        assert response.status == 200
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(
        page.locator("article").first.get_by_role("button", name="답변 제출", exact=True)
    ).to_be_visible()
    page.locator(".steps button").last.click()
    draft = page.locator("article").last.get_by_role("textbox")
    expect(draft).to_have_value("")
    draft.fill("새 인증에서 작성한 초안입니다.")
    page.evaluate("""async () => {
      window.releaseOldAnswer();
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""")
    expect(page.get_by_text("내 계정", exact=True)).to_be_visible()
    expect(draft).to_have_value("새 인증에서 작성한 초안입니다.")
    assert not p.generations
    assert not database_state(p.engine)["responses"]


def test_temporary_scope_block_stops_new_submissions(published_quiz):
    p = published_quiz
    page = open_quiz(p)
    page.locator(".steps button").last.click()
    card = page.locator("article").last
    card.get_by_role("textbox").fill("아직 저장하지 않은 답변입니다.")
    page.locator(".steps button").first.click()
    expect(card).not_to_be_visible()
    page.locator(".steps button").last.click()
    with Session(p.engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("article h2").filter(has_text="현재 사용할 수 없는 문제")).to_have_count(
        4, timeout=10000
    )
    expect(card.get_by_role("textbox")).to_have_value("아직 저장하지 않은 답변입니다.")
    expect(card.get_by_role("button", name="답변 제출", exact=True)).to_be_disabled()
    assert not p.submissions


@pytest.mark.parametrize("grading", ["UNCERTAIN", "FAILED"])
def test_final_ungraded_is_visible_and_excluded_from_denominator(published_quiz, grading):
    p = published_quiz
    p.grading = grading
    page = open_quiz(p)
    page.locator(".steps button").last.click()
    card = page.locator("article").last
    fill_answer(card)
    card.get_by_role("button", name="답변 제출", exact=True).click()
    expect(card.get_by_text("점수: 최종 미채점", exact=True)).to_be_visible(timeout=15000)
    page.get_by_role("link", name="결과 모아 보기").click()
    expect(page.get_by_text("합산할 채점 점수가 없습니다.", exact=True)).to_be_visible()
    assert len(database_state(p.engine)["grading_attempts"]) == 1


def test_outage_preserves_draft_and_recovery_does_not_generate(published_quiz, monkeypatch):
    p = published_quiz
    page = open_quiz(p)
    page.locator(".steps button").last.click()
    card = page.locator("article").last
    card.get_by_role("textbox").fill("연결이 끊겨도 유지할 답변입니다.")
    ready = p.app.state.database.readiness_code
    monkeypatch.setattr(p.app.state.database, "readiness_code", lambda: "DATABASE_UNAVAILABLE")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(
        page.get_by_text("서버에 연결할 수 없습니다. 잠시 후 다시 확인해 주세요.")
    ).to_be_visible()
    monkeypatch.setattr(p.app.state.database, "readiness_code", ready)
    page.get_by_role("button", name="다시 확인", exact=True).click()
    expect(card.get_by_role("textbox")).to_have_value("연결이 끊겨도 유지할 답변입니다.")
    assert not p.generations and not p.submissions


def test_mobile_keyboard_and_auth_expiry_remove_private_learning_view(published_quiz):
    p = published_quiz
    p.page.set_viewport_size({"width": 390, "height": 844})
    page = open_quiz(p)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator(".steps button").last.click()
    card = page.locator("article").last
    card.get_by_role("textbox").focus()
    page.keyboard.type("keyboard answer")
    page.keyboard.press("Tab")
    page.keyboard.press("ArrowRight")
    assert page.get_by_role("radio", checked=True).count() >= 1
    reset_password(p.engine, "replacement-browser-test-password")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
    expect(page.get_by_role("textbox", name="내 말로 설명해 주세요")).not_to_be_visible()
    assert "keyboard answer" not in page.content()
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0


@pytest.mark.parametrize("empty", [False, True])
def test_partial_and_empty_today_keep_truthful_state(quiz_browser, empty):
    p = quiz_browser
    if empty:
        apply(p.engine, document_for(revision=43, empty=True))
    else:
        p.reject_slot = 3
    page = p.page
    page.goto("/today")
    browser_login(page)
    if empty:
        expect(page.get_by_text("현재 출제할 수 있는 검증된 학습 내용이 없습니다.")).to_be_visible()
        assert not p.generations
        assert not database_state(p.engine)["daily_sessions"]
    else:
        expect(
            page.get_by_text("준비된 문제만 공개했습니다. 오늘 추가 출제는 하지 않습니다.")
        ).to_be_visible(timeout=15000)
        page.get_by_role("link", name="문제 풀기", exact=True).click()
        expect(page.locator("article")).to_have_count(3)
        assert len(p.generations) == 1


def test_previous_day_quiz_is_read_only_without_starting_today(published_quiz):
    p = published_quiz
    page = open_quiz(p)
    p.now += timedelta(days=1)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(
        page.get_by_text("날짜가 바뀌어 제출을 마쳤습니다. 이미 저장된 답변의 채점은 계속됩니다.")
    ).to_be_visible(timeout=10000)
    for button in page.get_by_role("button", name="답변 제출", exact=True).all():
        expect(button).to_be_disabled()
    assert not p.generations and not p.submissions
    assert not database_state(p.engine)["responses"]


def test_restore_state_is_displayed_without_automatic_resume(quiz_browser):
    p = quiz_browser
    page = open_quiz(p)
    prepare_restore(p.engine)
    page.get_by_role("link", name="오늘 화면", exact=True).click()
    expect(
        page.get_by_text("복원한 데이터의 확인이 필요합니다. 현재 조회만 할 수 있습니다.")
    ).to_be_visible(timeout=10000)
    page.get_by_role("link", name="문제 풀기", exact=True).click()
    expect(page.locator("article h2").filter(has_text="현재 사용할 수 없는 문제")).to_have_count(4)
    assert len(p.generations) == 1 and not p.submissions


def test_late_authenticated_read_cannot_restore_view_after_logout(published_quiz):
    p = published_quiz
    page = open_quiz(p)
    page.evaluate("""() => {
      const original = window.fetch;
      let held = false;
      window.fetch = async (...args) => {
        const response = await original(...args);
        if (!held && String(args[0]).endsWith('/api/v1/auth/session')) {
          held = true;
          const data = await response.json();
          return new Promise(resolve => { window.releaseAuthRead = () => resolve(
            new Response(JSON.stringify(data), {status: 200})
          ); });
        }
        return response;
      };
      window.dispatchEvent(new Event('focus'));
    }""")
    page.wait_for_function("typeof window.releaseAuthRead === 'function'")
    browser_logout(page)
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
    page.evaluate("""async () => {
      window.releaseAuthRead();
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""")
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
    expect(page.get_by_role("heading", name="오늘의 문제 풀기", exact=True)).not_to_be_visible()
    assert not p.generations


def test_generation_exhaustion_does_not_offer_questions_or_repeat_post(quiz_browser):
    p = quiz_browser
    p.reject_slot = "all"
    page = p.page
    page.goto("/today")
    browser_login(page)
    expect(page.get_by_text("오늘은 문제를 만들지 못했어요")).to_be_visible(timeout=15000)
    expect(page.get_by_role("link", name="문제 풀기", exact=True)).not_to_be_visible()
    assert len(p.generations) == 1
    calls = p.llm.calls
    assert len(calls) == 3
    expect(page.get_by_role("button", name="문제 준비 시작")).to_have_count(0)
    expect(page.get_by_text("문제 준비를 마쳤습니다.", exact=False)).to_have_count(0)
    page.reload()
    expect(page.locator('section[aria-labelledby="today-heading"]')).to_have_attribute(
        "aria-busy", "false"
    )
    assert len(p.generations) == 1 and p.llm.calls == calls
