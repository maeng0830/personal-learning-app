import json
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from personal_learning_app.auth import (
    AdminSession,
    LoginLimit,
    initialize_admin,
    reset_password,
)
from personal_learning_app.main import create_app

pytestmark = pytest.mark.integration
PASSWORD = "test-only-api-password"
PATH = "/api/v1/auth"


@pytest.fixture
def auth_client(database_settings, migrated_engine, frontend_dist):
    with TestClient(
        create_app(database_settings, frontend_dist),
        base_url=database_settings.app_origin,
        headers={"Origin": database_settings.app_origin},
    ) as client:
        yield client


def sign_in(client, password=PASSWORD):
    return client.post(PATH + "/login", json={"password": password})


def test_unconfigured_status_is_read_only_and_login_is_unavailable(auth_client, migrated_engine):
    assert auth_client.get(PATH + "/session").json() == {
        "authenticated": False,
        "admin_configured": False,
    }
    with Session(migrated_engine) as session:
        assert session.get(LoginLimit, 1) is None
    response = sign_in(auth_client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "ADMIN_NOT_CONFIGURED"


def test_login_cookie_hash_lifetime_and_read_only_status(auth_client, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    response = sign_in(auth_client)
    assert response.status_code == 200
    payload = response.json()
    token = response.cookies["pla_session"]
    assert payload["authenticated"] and payload["csrf_token"] != token
    assert token not in response.text and PASSWORD not in response.text
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Path=/" in cookie and "Max-Age=604800" in cookie
    assert "Domain=" not in cookie and "Secure" not in cookie
    with Session(migrated_engine) as session:
        row = session.get(AdminSession, sha256(token.encode()).digest())
        assert row.expires_at - row.created_at == timedelta(days=7)
        assert datetime.fromisoformat(payload["expires_at"]) == row.expires_at
        original = row.expires_at
    for _ in range(2):
        current = auth_client.get(PATH + "/session")
        assert current.json() == payload
        assert "set-cookie" not in current.headers
        assert current.headers["cache-control"] == "no-store"
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, sha256(token.encode()).digest()).expires_at == original
        assert session.get(LoginLimit, 1).attempt_count == 1


def test_secure_cookie_uses_configured_https_origin(
    database_settings, migrated_engine, frontend_dist
):
    initialize_admin(migrated_engine, PASSWORD)
    settings = database_settings.model_copy(update={"app_origin": "https://localhost"})
    with TestClient(
        create_app(settings, frontend_dist),
        base_url=settings.app_origin,
        headers={"Origin": settings.app_origin},
    ) as client:
        response = sign_in(client)
        assert response.status_code == 200 and "Secure" in response.headers["set-cookie"]
        csrf = response.json()["csrf_token"]
        response = client.post(PATH + "/logout", json={}, headers={"X-CSRF-Token": csrf})
        assert response.status_code == 204 and "Secure" in response.headers["set-cookie"]


def test_rate_limit_counts_failures_and_success_and_survives_restart(
    auth_client, migrated_engine, database_settings, frontend_dist, monkeypatch
):
    initialize_admin(migrated_engine, PASSWORD)
    assert sign_in(auth_client, "wrong-test-only-password").status_code == 401
    for _ in range(4):
        assert sign_in(auth_client).status_code == 200
    from personal_learning_app.auth import PASSWORD_HASH

    monkeypatch.setattr(
        PASSWORD_HASH, "verify", lambda *_: pytest.fail("Rate limit must precede hashing")
    )
    response = sign_in(auth_client)
    assert response.status_code == 429
    assert 1 <= int(response.headers["retry-after"]) <= 300
    with TestClient(
        create_app(database_settings, frontend_dist),
        base_url=database_settings.app_origin,
        headers={"Origin": database_settings.app_origin},
    ) as restarted:
        restarted.cookies.update(auth_client.cookies)
        assert restarted.get(PATH + "/session").json()["authenticated"] is True
        assert sign_in(restarted).status_code == 429
    with Session(migrated_engine) as session:
        assert session.get(LoginLimit, 1).attempt_count == 5


def test_login_window_reopens_using_database_time(auth_client, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    sign_in(auth_client)
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE auth_login_limits SET attempt_count=5, "
                "window_started_at=clock_timestamp()-interval '5 minutes'"
            )
        )
    assert sign_in(auth_client).status_code == 200
    with Session(migrated_engine) as session:
        assert session.get(LoginLimit, 1).attempt_count == 1


def test_logout_requires_origin_and_csrf_and_deletes_only_its_session(auth_client, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    first = sign_in(auth_client).json()
    token = auth_client.cookies["pla_session"]
    from personal_learning_app.auth import login, session_status

    other_token, _ = login(migrated_engine, PASSWORD, None)
    origin = auth_client.headers.pop("origin")
    for headers in (
        {"X-CSRF-Token": first["csrf_token"]},
        {"Origin": "http://attacker.example", "X-CSRF-Token": first["csrf_token"]},
    ):
        assert auth_client.post(PATH + "/logout", json={}, headers=headers).status_code == 403
    auth_client.headers["origin"] = origin
    assert auth_client.post(PATH + "/logout", json={}).status_code == 403
    assert (
        auth_client.post(PATH + "/logout", json={}, headers={"X-CSRF-Token": "wrong"}).status_code
        == 403
    )
    assert (
        auth_client.post(
            PATH + "/logout",
            json={},
            headers=[("X-CSRF-Token", first["csrf_token"]), ("X-CSRF-Token", first["csrf_token"])],
        ).status_code
        == 403
    )
    assert auth_client.get(PATH + "/session").json()["authenticated"]
    response = auth_client.post(
        PATH + "/logout", json={}, headers={"X-CSRF-Token": first["csrf_token"]}
    )
    assert response.status_code == 204 and response.content == b""
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert auth_client.get(PATH + "/session").json()["authenticated"] is False
    assert session_status(migrated_engine, token)["authenticated"] is False
    assert session_status(migrated_engine, other_token)["authenticated"] is True


def test_expired_and_version_mismatched_sessions_are_rejected_without_get_cleanup(
    auth_client, migrated_engine
):
    initialize_admin(migrated_engine, PASSWORD)
    response = sign_in(auth_client)
    token = response.cookies["pla_session"]
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE admin_sessions SET created_at=clock_timestamp()-interval '7 days', "
                "expires_at=clock_timestamp()"
            )
        )
    assert auth_client.get(PATH + "/session").json()["authenticated"] is False
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, sha256(token.encode()).digest()) is not None
    assert (
        auth_client.post(
            PATH + "/logout", json={}, headers={"X-CSRF-Token": response.json()["csrf_token"]}
        ).status_code
        == 401
    )
    assert sign_in(auth_client).status_code == 200
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, sha256(token.encode()).digest()) is None
    with migrated_engine.begin() as connection:
        connection.execute(
            text("UPDATE admin_credentials SET credential_version=credential_version+1")
        )
    assert auth_client.get(PATH + "/session").json()["authenticated"] is False


def test_relogin_rotates_current_session_and_reset_revokes_it(auth_client, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    first = sign_in(auth_client).cookies["pla_session"]
    second = sign_in(auth_client).cookies["pla_session"]
    assert first != second
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, sha256(first.encode()).digest()) is None
        assert session.scalar(select(func.count()).select_from(AdminSession)) == 1
    reset_password(migrated_engine, "new-test-only-api-password")
    assert auth_client.get(PATH + "/session").json()["authenticated"] is False


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"password": None},
        {"password": 123},
        {"password": "x" * 10},
        {"password": "x" * 129},
        {"password": "x" * 15 + "\ud800"},
        {"password": PASSWORD, "extra": "secret"},
    ],
)
def test_invalid_password_input_does_not_leak_or_reserve_attempt(
    auth_client, migrated_engine, body
):
    initialize_admin(migrated_engine, PASSWORD)
    response = auth_client.post(
        PATH + "/login", content=json.dumps(body), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert PASSWORD not in response.text and "secret" not in response.text
    with Session(migrated_engine) as session:
        assert session.get(LoginLimit, 1) is None


def test_missing_duplicate_or_wrong_origin_does_not_reserve_attempt(auth_client, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    origin = auth_client.headers.pop("origin")
    for origins in (
        [],
        [("Origin", "null")],
        [("Origin", "https://attacker.example")],
        [("Origin", origin), ("Origin", origin)],
    ):
        response = auth_client.post(PATH + "/login", json={"password": PASSWORD}, headers=origins)
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers
    with Session(migrated_engine) as session:
        assert session.get(LoginLimit, 1) is None


@pytest.mark.fresh_database
def test_schema_failure_blocks_auth_and_malformed_cookie_is_unauthenticated(
    auth_client, migrated_engine
):
    initialize_admin(migrated_engine, PASSWORD)
    auth_client.cookies.set("pla_session", "malformed")
    assert auth_client.get(PATH + "/session").json()["authenticated"] is False
    with migrated_engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num='future_revision'"))
    for response in (auth_client.get(PATH + "/session"), sign_in(auth_client)):
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SCHEMA_NOT_READY"
        assert PASSWORD not in response.text


def test_hash_errors_never_echo_password_or_stored_hash(
    database_settings, migrated_engine, frontend_dist, capsys
):
    initialize_admin(migrated_engine, PASSWORD)
    secret_hash = "private-test-only-invalid-hash"
    with migrated_engine.begin() as connection:
        connection.execute(
            text("UPDATE admin_credentials SET password_hash=:hash"), {"hash": secret_hash}
        )
    with TestClient(
        create_app(database_settings, frontend_dist),
        base_url=database_settings.app_origin,
        headers={"Origin": database_settings.app_origin},
        raise_server_exceptions=False,
    ) as client:
        response = sign_in(client)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    captured = capsys.readouterr()
    for secret in (PASSWORD, secret_hash):
        assert secret not in response.text + captured.out + captured.err
