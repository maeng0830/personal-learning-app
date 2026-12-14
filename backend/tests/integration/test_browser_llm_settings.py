import pytest
from playwright.sync_api import expect
from test_browser_auth import browser_login
from test_browser_auth import chromium as chromium
from test_browser_quiz import quiz_browser as quiz_browser
from test_browser_quiz import quiz_runtime as quiz_runtime

from personal_learning_app import openai_request

pytestmark = pytest.mark.integration


def fill(region, model, tokens):
    region.get_by_role("combobox").select_option(model)
    region.get_by_label("최대 출력 토큰").fill(tokens)
    region.get_by_label("제한 시간").fill("60")


def test_missing_key_and_empty_selection(quiz_browser, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    p = quiz_browser
    page = p.page
    page.goto("/history")
    browser_login(page)
    page.get_by_role("link", name="LLM 설정").click()
    expect(page.get_by_role("alert")).to_contain_text("OPENAI_API_KEY")
    budget = page.get_by_role("region", name="이번 달 공용 예산")
    expect(budget).to_contain_text("서버에서 외부 전송을 차단")
    expect(budget).to_contain_text("계산에 별도 요금이 발생하면 위 예산에 포함되지 않습니다")
    expect(budget.locator("dd")).to_have_text(["10", "0", "0", "10"])
    expect(page.get_by_text("미설정", exact=True)).to_have_count(2)
    for name in ("퀴즈 출제", "주관식 채점"):
        region = page.get_by_role("region", name=name)
        expect(region.get_by_role("combobox")).to_have_value("")
        expect(region.get_by_role("button")).to_be_disabled()
    assert not p.generations and not p.llm.calls


def test_save_and_resolve_conflict_without_overwriting_other_draft(quiz_browser, monkeypatch):
    key = "sk-fake-only-browser"
    monkeypatch.setenv("OPENAI_API_KEY", key)
    p = quiz_browser
    page = p.page
    page.set_viewport_size({"width": 375, "height": 820})
    page.goto("/settings/llm")
    browser_login(page)
    quiz = page.get_by_role("region", name="퀴즈 출제")
    grading = page.get_by_role("region", name="주관식 채점")
    expect(quiz.get_by_role("combobox")).to_have_value("")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    second = p.context.new_page()
    second.goto("/settings/llm")
    other = second.get_by_role("region", name="퀴즈 출제")
    expect(other.get_by_text("미설정")).to_be_visible()

    fill(grading, "gpt-6-luna", "4096")
    fill(quiz, "gpt-6-luna", "8192")
    fill(other, "gpt-6.2-sol", "5000")
    other.get_by_role("button").click()
    expect(other.get_by_role("status")).to_contain_text("저장했습니다")
    quiz.get_by_role("button").click()
    expect(quiz.get_by_role("alert")).to_contain_text("먼저 저장")
    expect(quiz.get_by_label("최대 출력 토큰")).to_have_value("8192")
    quiz.get_by_role("button", name="최신 설정 불러오기").click()
    expect(quiz.get_by_role("combobox")).to_have_value("gpt-6.2-sol")
    expect(quiz.get_by_label("최대 출력 토큰")).to_have_value("5000")
    expect(grading.get_by_label("최대 출력 토큰")).to_have_value("4096")
    grading.get_by_role("button").click()
    expect(grading.get_by_role("status")).to_contain_text("저장했습니다")
    quiz.get_by_label("제한 시간").fill("45")
    quiz.get_by_role("button").click()
    expect(quiz.get_by_text("버전 2", exact=False)).to_be_visible()
    page.reload()
    expect(quiz.get_by_label("제한 시간")).to_have_value("45")
    expect(grading.get_by_role("combobox")).to_have_value("gpt-6-luna")
    assert key not in page.content()
    assert not p.generations and not p.submissions and not p.llm.calls


@pytest.mark.parametrize("change", ["price", "key", "version"])
def test_reload_updates_availability_and_protects_other_draft(quiz_browser, monkeypatch, change):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-only-browser")
    page = quiz_browser.page
    page.goto("/settings/llm")
    browser_login(page)
    quiz = page.get_by_role("region", name="퀴즈 출제")
    grading = page.get_by_role("region", name="주관식 채점")
    for region in (quiz, grading):
        fill(region, "gpt-6-luna", "4096")
        region.get_by_role("button").click()
        expect(region.get_by_role("status")).to_contain_text("저장했습니다")
    grading.get_by_label("최대 출력 토큰").fill("5000")
    grading.get_by_label("제한 시간").fill("45")
    if change == "price":
        sol = "gpt-6.2-sol"
        monkeypatch.setattr(openai_request, "PRICES", {sol: openai_request.PRICES[sol]})
    elif change == "key":
        monkeypatch.delenv("OPENAI_API_KEY")
    else:
        second = quiz_browser.context.new_page()
        second.goto("/settings/llm")
        for name in ("퀴즈 출제", "주관식 채점"):
            other = second.get_by_role("region", name=name)
            fill(other, "gpt-6.2-sol", "6000")
            other.get_by_role("button").click()
            expect(other.get_by_role("status")).to_contain_text("저장했습니다")

    quiz.get_by_role("button").click()
    quiz.get_by_role("button", name="최신 설정 불러오기").click()
    expect(quiz.get_by_role("status")).to_contain_text("최신 설정")
    expect(grading.get_by_label("최대 출력 토큰")).to_have_value("5000")
    expect(grading.get_by_label("제한 시간")).to_have_value("45")
    save = grading.get_by_role("button", name="주관식 채점 설정 저장")
    expect(save).to_be_disabled()
    if change == "price":
        expect(grading.get_by_role("combobox")).to_have_value("")
        expect(grading.get_by_role("alert")).to_contain_text("다시 선택")
        grading.get_by_role("combobox").select_option(sol)
        save.click()
        expect(grading.get_by_text("버전 2 · gpt-6.2-sol", exact=False)).to_be_visible()
    elif change == "key":
        for region in (quiz, grading):
            expect(region.get_by_text("서버 키를 확인할 수 없어", exact=False)).to_be_visible()
            expect(region.get_by_role("combobox")).to_have_value("gpt-6-luna")
    else:
        expect(grading.get_by_role("alert")).to_contain_text("편집 중")
        expect(grading.get_by_role("combobox")).to_have_value("gpt-6-luna")
        grading.get_by_role("button", name="최신 설정 불러오기").click()
        expect(grading.get_by_label("최대 출력 토큰")).to_have_value("6000")
        expect(grading.get_by_role("combobox")).to_have_value("gpt-6.2-sol")
    assert not quiz_browser.generations and not quiz_browser.llm.calls


def test_explicit_refresh_preserves_draft_and_previous_list(quiz_browser, monkeypatch):
    from personal_learning_app.api import llm

    calls = []

    async def models(key):
        calls.append(key)
        if len(calls) == 1:
            return {"gpt-6.2-sol": None, "unknown": None}, None
        return None, "ACCESS_DENIED"

    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-only-browser")
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", "count-cost-risk-data-and-paid-approved")
    monkeypatch.setattr(llm, "list_models", models)
    page = quiz_browser.page
    page.goto("/settings/llm")
    browser_login(page)
    region = page.get_by_role("region", name="퀴즈 출제")
    update = page.get_by_role("button", name="모델 목록 업데이트")
    expect(update).to_be_enabled()
    fill(region, "gpt-6-luna", "6000")
    assert not calls
    update.click()
    expect(region.get_by_role("combobox")).to_have_value("")
    expect(region.get_by_label("최대 출력 토큰")).to_have_value("6000")
    expect(region.get_by_role("button")).to_be_disabled()
    update.click()
    expect(page.get_by_text("목록 갱신 실패", exact=False)).to_be_visible()
    expect(region.locator("select option")).to_have_text(["모델 선택", "gpt-6.2-sol"])
    assert len(calls) == 2 and not quiz_browser.llm.calls


def test_usage_month_and_reload_do_not_generate(quiz_browser):
    p = quiz_browser
    page = p.page
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto("/settings/usage")
    browser_login(page)
    expect(page.get_by_role("heading", name="호출 시도 0건")).to_be_visible()
    heading = page.locator("#usage-month")
    current = heading.inner_text()
    page.get_by_role("button", name="이전 달").click()
    expect(heading).not_to_have_text(current)
    expect(page.get_by_role("button", name="다음 달")).to_be_enabled()
    page.get_by_role("button", name="이번 달").click()
    expect(heading).to_have_text(current)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.reload()
    expect(page.get_by_text("이 달에 비용을 예약한 호출이 없습니다.")).to_be_visible()
    assert not p.generations and not p.submissions and not p.llm.calls


def test_usage_review_and_pending_details(quiz_browser):
    page = quiz_browser.page
    page.set_viewport_size({"width": 360, "height": 800})

    def pending(route):
        report = route.fetch().json()
        report["budget"].update(
            reserved_usd="0.06", remaining_usd="9.94", reconciliation_required=True
        )
        report["count"] = 1
        shared = dict(
            purpose="QUIZ_GENERATION",
            model="gpt-6.2-sol",
            input_tokens=None,
            output_tokens=None,
            amount_usd="0.06",
        )
        report["groups"] = [
            dict(shared, day=report["budget"]["month"] + "-01", count=1, pending_usd="0.06")
        ]
        report["attempts"] = [
            dict(
                shared,
                attempt_id="example-id",
                reserved_at=report["budget"]["month"] + "-01T01:00:00Z",
                source="PENDING",
                review_required=True,
                http_status=429,
                error_code="PERMANENT_ERROR",
                counted_input=8000,
                cached_tokens=None,
                cache_write_tokens=None,
                reasoning_tokens=None,
                reserved_usd="0.06",
                settled_usd=None,
            )
        ]
        route.fulfill(json=report)

    page.route("**/llm/usage?*", pending)
    page.goto("/settings/usage")
    browser_login(page)
    page.get_by_text("추가 대조 필요 · 비용 확인 중 · 0.06 USD").click()
    expect(page.get_by_text("HTTP 429", exact=False)).to_be_visible()
    expect(page.get_by_text("사전 계산 입력 8,000", exact=False)).to_be_visible()
    expect(page.get_by_text("응답 기준 정산 미확인", exact=False)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
