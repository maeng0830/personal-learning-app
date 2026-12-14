import socket
from contextlib import contextmanager
from threading import Thread
from time import monotonic, sleep

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from personal_learning_app.auth import initialize_admin, reset_password
from personal_learning_app.main import create_app

pytestmark = pytest.mark.integration
PASSWORD = "browser-11!"


@pytest.fixture(scope="module")
def chromium():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            yield browser
        finally:
            browser.close()


@contextmanager
def serve_browser_app(database_settings, **options):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://localhost:{listener.getsockname()[1]}"
    settings = database_settings.model_copy(update={"app_origin": origin})
    app = create_app(settings, **options)
    server = uvicorn.Server(
        uvicorn.Config(app, log_config=None, access_log=False, proxy_headers=False)
    )
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = monotonic() + 10
        while not server.started and thread.is_alive() and monotonic() < deadline:
            sleep(0.02)
        assert server.started, "Browser test application failed to start"
        yield origin, app
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
        assert not thread.is_alive(), "Browser test application failed to stop"


@pytest.fixture
def browser_app(database_settings, migrated_engine):
    with serve_browser_app(database_settings) as running:
        yield running


@pytest.fixture
def browser_page(chromium, browser_app):
    origin, _ = browser_app
    context = chromium.new_context(base_url=origin)
    try:
        yield context.new_page()
    finally:
        context.close()


def browser_login(page):
    page.get_by_label("관리자 비밀번호").fill(PASSWORD)
    page.get_by_label("관리자 비밀번호").press("Enter")
    expect(page.locator("main.learning-shell")).to_be_visible()


def browser_logout(page):
    page.get_by_text("내 계정", exact=True).click()
    expect(page.get_by_text("로그인 만료 시각")).to_be_visible()
    page.get_by_role("button", name="로그아웃", exact=True).click()


def test_public_guide_and_rejected_login(browser_page, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    page = browser_page
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.goto("/login")
    page.get_by_role("link", name="사용 가이드").click()
    expect(page.get_by_role("heading", name="처음 설정하기")).to_be_visible()
    page.reload()
    expect(page.get_by_role("heading", name="사용 가이드")).to_be_visible()
    expect(page.get_by_role("navigation")).to_have_count(0)
    page.get_by_role("link", name="로그인 화면으로 이동").click()
    for code, message in [
        ("ORIGIN_REJECTED", "포트 번호"),
        ("CSRF_REJECTED", "로그인 상태"),
        ("UNKNOWN", "접근 권한"),
    ]:
        page.route(
            "**/auth/login",
            lambda route, *, reason=code: route.fulfill(
                status=403, json={"error": {"code": reason, "message": "internal-only"}}
            ),
            times=1,
        )
        page.get_by_label("관리자 비밀번호").fill(PASSWORD)
        page.get_by_role("button", name="로그인", exact=True).click()
        expect(page.get_by_role("alert")).to_contain_text(message)
        expect(page.get_by_role("alert")).not_to_contain_text("internal-only")
    assert not any("/api/v1/quiz/" in url for url in requests)


def test_browser_setup_login_refresh_reconnect_and_logout(browser_page, migrated_engine):
    page = browser_page
    page.goto("/")
    expect(page.get_by_text("관리자 비밀번호를 먼저 설정해 주세요.")).to_be_visible()
    initialize_admin(migrated_engine, PASSWORD)
    page.get_by_role("button", name="다시 확인").click()
    page.get_by_label("관리자 비밀번호").fill("x" * 10)
    page.get_by_role("button", name="로그인", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("11~128자")
    page.get_by_label("관리자 비밀번호").fill("wrong-browser-test-password")
    page.get_by_role("button", name="로그인", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("비밀번호를 확인")
    browser_login(page)
    cookies = page.context.cookies()
    cookie = next(cookie for cookie in cookies if cookie["name"] == "pla_session")
    assert cookie["httpOnly"] and cookie["sameSite"] == "Strict" and not cookie["secure"]
    assert "pla_session" not in page.evaluate("document.cookie")
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    expires = page.evaluate(
        "fetch('/api/v1/auth/session').then(r => r.json()).then(r => r.expires_at)"
    )
    page.reload()
    expect(page.locator("main.learning-shell")).to_be_visible()
    assert (
        page.evaluate("fetch('/api/v1/auth/session').then(r => r.json()).then(r => r.expires_at)")
        == expires
    )
    reconnected = page.context.new_page()
    try:
        reconnected.goto(page.url)
        expect(reconnected.locator("main.learning-shell")).to_be_visible()
        browser_logout(reconnected)
        expect(reconnected.get_by_label("관리자 비밀번호")).to_be_visible()
    finally:
        reconnected.close()
    page.reload()
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()


def test_browser_csrf_and_cross_origin_requests_cannot_log_out(
    browser_page, migrated_engine, browser_app
):
    initialize_admin(migrated_engine, PASSWORD)
    page = browser_page
    page.goto("/")
    browser_login(page)
    assert (
        page.evaluate("""fetch('/api/v1/auth/logout', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
    }).then(r => r.status)""")
        == 403
    )
    origin, _ = browser_app
    foreign = page.context.new_page()
    try:
        foreign.goto(origin.replace("localhost", "127.0.0.1"))
        result = foreign.evaluate(
            """async origin => {
            try {
                await fetch(origin + '/api/v1/auth/logout', {
                    method: 'POST', credentials: 'include',
                    headers: {'Content-Type': 'application/json'}, body: '{}'
                });
                return 'allowed';
            } catch { return 'blocked'; }
        }""",
            origin,
        )
        assert result == "blocked"
    finally:
        foreign.close()
    page.reload()
    expect(page.locator("main.learning-shell")).to_be_visible()


def test_browser_outage_preserves_cookie_and_password_reset_revokes_session(
    browser_page, migrated_engine, browser_app, monkeypatch
):
    initialize_admin(migrated_engine, PASSWORD)
    page = browser_page
    page.goto("/")
    browser_login(page)
    _, app = browser_app
    ready = app.state.database.readiness_code
    monkeypatch.setattr(app.state.database, "readiness_code", lambda: "DATABASE_UNAVAILABLE")
    browser_logout(page)
    expect(
        page.get_by_text("서버에 연결할 수 없습니다. 잠시 후 다시 확인해 주세요.")
    ).to_be_visible()
    assert any(cookie["name"] == "pla_session" for cookie in page.context.cookies())
    page.reload()
    expect(
        page.get_by_text("서버에 연결할 수 없습니다. 잠시 후 다시 확인해 주세요.")
    ).to_be_visible()
    assert any(cookie["name"] == "pla_session" for cookie in page.context.cookies())
    monkeypatch.setattr(app.state.database, "readiness_code", ready)
    page.get_by_role("button", name="다시 확인").click()
    expect(page.locator("main.learning-shell")).to_be_visible()
    reset_password(migrated_engine, "new-browser-test-only-password")
    page.reload()
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
    expect(page.get_by_text("학습 기능을 준비하고 있습니다.")).not_to_be_visible()


def test_browser_expiry_timer_removes_authenticated_view(browser_page, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    page = browser_page
    page.clock.install()
    page.goto("/")
    browser_login(page)
    page.clock.fast_forward(604800001)
    expect(page.get_by_label("관리자 비밀번호")).to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("유효 기간이 끝났습니다")
