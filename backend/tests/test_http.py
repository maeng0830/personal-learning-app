from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from personal_learning_app.main import create_app


def test_liveness_and_ui_work_without_database(client: TestClient):
    assert client.get("/health/live").json() == {"status": "ok"}
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'id="root"' in response.text
    assert client.get("/assets/app.js").status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/help",
        "/today",
        "/history",
        "/learning",
        f"/quiz/{UUID(int=1)}",
        f"/quiz/{UUID(int=1)}/result",
    ],
)
def test_learning_routes_serve_only_the_spa_shell(client: TestClient, path: str):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'id="root"' in response.text


@pytest.mark.parametrize(
    "path", ["/quiz/bad-id", "/quiz/history", "/today/unknown", "/learning/unknown"]
)
def test_unimplemented_learning_routes_are_not_spa_html(client: TestClient, path: str):
    assert client.get(path).status_code == 404


def test_readiness_fails_without_database_and_does_not_leak_details(client: TestClient):
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "code": "DATABASE_UNAVAILABLE"}
    assert response.headers["cache-control"] == "no-store"
    assert "unit-test-password" not in response.text


def test_auth_database_failure_is_not_reported_as_invalid_password(client: TestClient, settings):
    response = client.post(
        "/api/v1/auth/login",
        json={"password": "test-only-secret-password"},
        headers={"Origin": settings.app_origin},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert response.headers["cache-control"] == "no-store"
    assert "test-only-secret-password" not in response.text


@pytest.mark.parametrize("path", ["/api/v1/missing", "/health/missing", "/assets/missing.js"])
def test_missing_routes_are_not_spa_html(client: TestClient, path: str):
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_invalid_method_and_disabled_docs(client: TestClient):
    assert client.post("/").status_code == 405
    assert client.post("/health/live").status_code == 405
    assert client.get("/login").status_code == 200
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_untrusted_host_is_rejected(client: TestClient):
    assert client.get("/health/live", headers={"Host": "attacker.example"}).status_code == 400


def test_request_identifier_is_server_generated(client: TestClient):
    response = client.get("/health/live", headers={"X-Request-ID": "untrusted-value"})
    request_id = response.headers["x-request-id"]
    assert len(request_id) == 32
    assert request_id != "untrusted-value"
    int(request_id, 16)


def test_missing_frontend_fails_clearly(settings, tmp_path: Path):
    with pytest.raises(RuntimeError, match="Frontend build is missing"):
        create_app(settings, tmp_path)
