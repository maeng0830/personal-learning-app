import pytest
from knowledge_helpers import SCOPE, encoded_export
from playwright.sync_api import expect
from test_browser_auth import browser_login
from test_browser_auth import chromium as chromium
from test_browser_quiz import quiz_runtime as quiz_runtime
from test_browser_quiz import serve_quiz_browser
from test_corrections import corrected, receive, report
from test_knowledge_storage import apply
from test_review import blocked, proposal

from personal_learning_app.corrections import export_requests

pytestmark = pytest.mark.integration
PATH = "/knowledge/issues"


@pytest.fixture
def inbox(quiz_runtime, chromium, tmp_path):
    p = quiz_runtime
    p.settings = p.settings.model_copy(update={"knowledge_export_dir": tmp_path})
    apply(p.engine, blocked(43))
    root = tmp_path / SCOPE.relative_dir / "reviews"
    root.mkdir(parents=True)
    for rev in (1, 2):
        value = proposal(rev)
        if rev == 2:
            value["explanation"] = " " * 120 + value["explanation"]
            value["patch"]["after"] = "<b>재검토</b>\n  준비"
        raw, metadata = encoded_export(value)
        name = value["manifest_id"]
        (root / f"{name}.json").write_bytes(raw)
        (root / f"{name}.meta.json").write_bytes(metadata)
    yield from serve_quiz_browser(p, chromium)
    assert not p.generations and not p.llm.calls


def load_review(page, rev):
    page.get_by_label("검토 파일 ID").fill(f"knowledge-review-{rev}")
    page.get_by_role("button", name="가져오기").click()
    expect(page.get_by_text(f"수정안 {rev} · 이슈 버전", exact=False)).to_be_visible()


def test_inbox_stale_confirmation_and_sync(inbox):
    p, page = inbox, inbox.page
    page.set_viewport_size({"width": 375, "height": 780})
    page.goto(PATH)
    browser_login(page)
    expect(page.get_by_text("등록된 이슈가 없습니다.")).to_be_visible()
    page.get_by_label("검토 파일 ID").fill("../secret")
    page.get_by_role("button", name="가져오기").click()
    expect(page.get_by_text("경로와 확장자", exact=False)).to_be_visible()
    load_review(page, 1)
    expect(page.get_by_text("대기", exact=True)).to_be_visible()
    expect(page.get_by_text("준비", exact=True)).to_be_visible()
    approve = page.get_by_role("button", name="수정 승인")
    confirm = page.get_by_role("checkbox")
    expect(approve).to_be_disabled()
    confirm.check()
    expect(approve).to_be_enabled()
    other = p.context.new_page()
    other.goto(PATH)
    load_review(other, 2)
    page.bring_to_front()
    expect(page.get_by_text("검토 상태가 바뀌었습니다.", exact=False)).to_be_visible(timeout=10000)
    expect(confirm).not_to_be_checked()
    expect(approve).to_be_disabled()
    assert page.locator(".review-patch p").last.text_content() == "<b>재검토</b>\n  준비"
    page.get_by_role("button", name="이전 입력을 지우고 다시 검토").click()
    expect(approve).to_be_disabled()
    confirm.check()
    approve.click()
    expect(page.get_by_text("수정 승인 · 실행 대기", exact=True)).to_be_visible()
    expect(approve).to_have_count(0)
    page.get_by_text("승인 대상 해시 확인").click()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    (request,) = export_requests(p.engine, "knowledge")["requests"]
    assert request["revision"] == 2
    assert receive(p, report(request, status="APPLYING")) == "APPLYING"
    expect(page.get_by_text("수정 승인 · 적용 중", exact=True)).to_be_visible(timeout=10000)
    full = corrected() | {"manifest_id": "knowledge-r44", "export_revision": 44}
    assert receive(p, report(request, n=2, full=full)) == "SYNCING"
    page.reload()
    expect(page.get_by_text("수정 승인 · 동기화·재검증 대기", exact=True)).to_be_visible()
    apply(p.engine, full)
    expect(page.get_by_text("정정 확인 완료 · 적용·재검증 완료", exact=True)).to_be_visible(
        timeout=10000
    )
    expect(page.get_by_text("학습 범위에 추가되지 않습니다.", exact=False)).to_be_visible()
    page.get_by_role("link", name="검토함으로 돌아가기").click()
    expect(page.get_by_role("link", name="issue:ttl")).to_be_visible()
    page.get_by_label("검토 상태").select_option("OPEN")
    expect(page.get_by_text("해당 상태의 이슈가 없습니다.")).to_be_visible()
    page.get_by_label("검토 상태").select_option("RESOLVED")
    expect(page.get_by_text("정정 확인 완료 · 적용·재검증 완료", exact=True)).to_be_visible()


def test_inbox_defer_dispute_and_history(inbox):
    page = inbox.page
    page.goto(PATH)
    browser_login(page)
    load_review(page, 1)
    page.get_by_role("button", name="보류").click()
    expect(page.get_by_text("수정안 1 · 보류", exact=True)).to_be_visible()
    dispute = page.get_by_role("button", name="이의 제기")
    expect(dispute).to_be_disabled()
    page.get_by_label("이의 제기 사유", exact=False).fill("다른 버전의 근거입니다.")
    dispute.click()
    expect(page.get_by_text("새 수정안이 올 때까지", exact=False)).to_be_visible()
    page.get_by_role("link", name="검토함", exact=True).click()
    page.get_by_role("link", name=proposal()["explanation"]).click()
    expect(page.get_by_text("다른 버전의 근거입니다.")).to_be_visible()
    expect(page.get_by_role("button", name="수정 승인")).to_have_count(0)
    assert not export_requests(inbox.engine, "knowledge")["requests"]
