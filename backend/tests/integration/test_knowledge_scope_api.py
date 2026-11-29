import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Barrier, Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from knowledge_helpers import encoded_export, example_document
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from personal_learning_app.api import knowledge as api
from personal_learning_app.auth import (
    AdminCredential,
    AdminSession,
    LoginLimit,
    initialize_admin,
    logout,
    reset_password,
)
from personal_learning_app.knowledge import parse_export
from personal_learning_app.knowledge_imports import finish_import, start_import
from personal_learning_app.knowledge_models import KnowledgeImport, KnowledgeScope, KnowledgeVault
from personal_learning_app.main import create_app

pytestmark = pytest.mark.integration
PATH = "/api/v1/knowledge/scopes"
PASSWORD = "test-only-scope-api-password"
REGISTRATION = {
    "scope_key": "knowledge",
    "vault_id": "vault:demo",
    "scope_id": "scope:demo:states",
    "relative_dir": "unpublished/export",
}


@pytest.fixture
def scope_client(database_settings, migrated_engine, frontend_dist):
    with TestClient(
        create_app(database_settings, frontend_dist),
        base_url=database_settings.app_origin,
        headers={"Origin": database_settings.app_origin},
    ) as client:
        yield client


@pytest.fixture
def signed_in(scope_client, migrated_engine):
    initialize_admin(migrated_engine, PASSWORD)
    response = scope_client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200
    scope_client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return scope_client


def counts(engine):
    with Session(engine) as session:
        return tuple(
            session.scalar(select(func.count()).select_from(model))
            for model in (KnowledgeVault, KnowledgeScope, KnowledgeImport)
        )


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"]


def wait_for_auth_lock(engine, pending, table):
    deadline = monotonic() + 2
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while monotonic() < deadline:
            waiting = observer.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE datname=current_database() AND wait_event_type='Lock' "
                    "AND query LIKE :table)"
                ),
                {"table": f"%{table}%"},
            )
            if waiting:
                return
            assert not pending.done()
            sleep(0.02)
    pytest.fail("Authentication row lock was not observed")


def test_admin_required_for_all_scope_endpoints(scope_client, migrated_engine):
    for response in (
        scope_client.get(PATH),
        scope_client.post(PATH, json=REGISTRATION),
        scope_client.patch(
            PATH + "/unknown", json={"expected_configuration_version": 1, "enabled": False}
        ),
    ):
        assert_error(response, 401, "AUTH_REQUIRED")
    assert counts(migrated_engine) == (0, 0, 0)


def test_register_list_and_change_configuration(signed_in, migrated_engine, database_settings):
    response = signed_in.post(PATH, json=REGISTRATION)
    assert response.status_code == 201
    first = response.json()
    assert first == {
        **REGISTRATION,
        "enabled": True,
        "configuration_version": 1,
        "sync_state": "EMPTY",
        "requires_new_revision": False,
        "last_error_code": None,
        "head": None,
    }
    assert "set-cookie" not in response.headers
    assert not (database_settings.knowledge_export_dir / REGISTRATION["relative_dir"]).exists()
    assert signed_in.get(PATH).json() == {"scopes": [first]}
    assert_error(signed_in.post(PATH, json=REGISTRATION), 409, "CONFIGURATION_CONFLICT")
    alias = {**REGISTRATION, "scope_key": "alias"}
    assert_error(signed_in.post(PATH, json=alias), 409, "CONFIGURATION_CONFLICT")
    # 경로 변경은 먼저 비활성화해야 하며 재활성화가 차단을 해제하지 않습니다.
    assert_error(
        signed_in.patch(
            PATH + "/knowledge", json={"expected_configuration_version": 1, "relative_dir": "other"}
        ),
        409,
        "CONFIGURATION_CONFLICT",
    )
    disabled = signed_in.patch(
        PATH + "/knowledge", json={"expected_configuration_version": 1, "enabled": False}
    )
    assert disabled.status_code == 200 and disabled.json()["configuration_version"] == 2
    assert_error(
        signed_in.patch(
            PATH + "/knowledge", json={"expected_configuration_version": 1, "enabled": True}
        ),
        409,
        "CONFIGURATION_CONFLICT",
    )
    changed = signed_in.patch(
        PATH + "/knowledge", json={"expected_configuration_version": 2, "relative_dir": "other"}
    )
    assert changed.status_code == 200 and changed.json()["sync_state"] == "BLOCKED"
    enabled = signed_in.patch(
        PATH + "/knowledge", json={"expected_configuration_version": 3, "enabled": True}
    )
    assert enabled.json()["configuration_version"] == 4
    assert enabled.json()["sync_state"] == "BLOCKED"
    same = signed_in.patch(
        PATH + "/knowledge", json={"expected_configuration_version": 4, "enabled": True}
    )
    assert same.json() == enabled.json()
    assert_error(
        signed_in.patch(
            PATH + "/unknown", json={"expected_configuration_version": 1, "enabled": False}
        ),
        404,
        "SCOPE_NOT_FOUND",
    )
    assert counts(migrated_engine) == (1, 1, 0)


def test_list_is_read_only_and_hides_lease_and_authentication(
    signed_in, migrated_engine, monkeypatch
):
    signed_in.post(PATH, json=REGISTRATION)
    with Session(migrated_engine) as session, session.begin():
        ticket = start_import(session, "knowledge-r42")
    with Session(migrated_engine) as session:
        row = session.get(AdminSession, sha256(signed_in.cookies["pla_session"].encode()).digest())
        original_expiry = row.expires_at
        original_attempts = session.get(LoginLimit, 1).attempt_count

    def no_files(*args, **kwargs):
        pytest.fail("Listing must not read exports")

    from personal_learning_app import knowledge_files

    monkeypatch.setattr(knowledge_files, "load_export", no_files)
    signed_in.headers.pop("Origin")
    signed_in.headers.pop("X-CSRF-Token")
    for _ in range(2):
        response = signed_in.get(PATH)
        assert response.status_code == 200
        assert response.json()["scopes"][0]["sync_state"] == "SYNCING"
        for secret in (str(ticket.token), signed_in.cookies["pla_session"], row.csrf_token):
            assert secret not in response.text
        assert "lease_token" not in response.text and "lease_manifest_id" not in response.text
        assert "set-cookie" not in response.headers
    with Session(migrated_engine) as session:
        assert session.get(KnowledgeScope, "knowledge").lease_token == ticket.token
        assert session.get(AdminSession, row.token_hash).expires_at == original_expiry
        assert session.get(LoginLimit, 1).attempt_count == original_attempts
    assert counts(migrated_engine) == (1, 1, 0)


def test_current_head_sorted_list_and_configuration_cancels_import(signed_in, migrated_engine):
    assert signed_in.post(PATH, json=REGISTRATION).status_code == 201
    with Session(migrated_engine) as session, session.begin():
        ticket = start_import(session, "knowledge-r42")
    validated = parse_export(
        *encoded_export(example_document("knowledge-r42")),
        scope=ticket.scope,
        manifest_id=ticket.manifest_id,
        now=ticket.started_at,
    )
    with Session(migrated_engine) as session, session.begin():
        imported = finish_import(session, ticket, validated)
    assert (
        signed_in.post(
            PATH,
            json={
                **REGISTRATION,
                "scope_key": "alpha",
                "scope_id": "scope:other",
                "enabled": False,
            },
        ).status_code
        == 201
    )
    rows = signed_in.get(PATH).json()["scopes"]
    assert [row["scope_key"] for row in rows] == ["alpha", "knowledge"]
    assert rows[0]["head"] is None and not rows[0]["enabled"]
    head = rows[1]["head"]
    assert set(head) == {
        "import_id",
        "manifest_id",
        "export_revision",
        "manifest_sha256",
        "applied_at",
    }
    assert head["import_id"] == str(imported.import_id)
    assert head["manifest_id"] == "knowledge-r42" and head["export_revision"] == 42
    with Session(migrated_engine) as session, session.begin():
        ticket = start_import(session, "knowledge-r43")
    changed = signed_in.patch(
        PATH + "/knowledge", json={"expected_configuration_version": 1, "enabled": False}
    )
    assert changed.status_code == 200 and changed.json()["head"] == head
    assert changed.json()["sync_state"] == "BLOCKED"
    with Session(migrated_engine) as session:
        scope = session.get(KnowledgeScope, "knowledge")
        assert scope.lease_token is None and scope.requires_new_revision
        assert scope.current_import_id == imported.import_id
    assert counts(migrated_engine) == (1, 2, 1)


def test_invalid_patch_paths_preserve_disabled_configuration(signed_in, migrated_engine):
    assert signed_in.post(PATH, json={**REGISTRATION, "enabled": False}).status_code == 201
    for path in ("../private-note", "/private-note", "", "a//b", "a\\b", "\ud800", "a" * 513):
        response = signed_in.patch(
            PATH + "/knowledge",
            content=json.dumps({"expected_configuration_version": 1, "relative_dir": path}),
            headers={"Content-Type": "application/json"},
        )
        assert_error(response, 422, "INVALID_INPUT")
        assert "private-note" not in response.text
    with Session(migrated_engine) as session:
        row = session.get(KnowledgeScope, "knowledge")
        assert row.configuration_version == 1 and not row.enabled
        assert row.relative_dir == REGISTRATION["relative_dir"]


@pytest.mark.parametrize("mixed", [False, True])
def test_bearer_cannot_manage_scopes(signed_in, migrated_engine, mixed):
    if not mixed:
        signed_in.cookies.clear()
    signed_in.headers["Authorization"] = "Bearer private-test-only-token"
    for response in (
        signed_in.get(PATH),
        signed_in.post(PATH, json=REGISTRATION),
        signed_in.patch(
            PATH + "/knowledge", json={"expected_configuration_version": 1, "enabled": False}
        ),
    ):
        assert_error(response, 403, "AMBIGUOUS_AUTH" if mixed else "SCOPE_FORBIDDEN")
        assert "private-test-only-token" not in response.text
    assert counts(migrated_engine) == (0, 0, 0)


@pytest.mark.parametrize(
    "kind",
    [
        "missing_origin",
        "wrong_origin",
        "duplicate_origin",
        "missing_csrf",
        "wrong_csrf",
        "duplicate_csrf",
    ],
)
@pytest.mark.parametrize("method", ["post", "patch"])
def test_changes_require_exact_origin_and_csrf(signed_in, migrated_engine, kind, method):
    signed_in.post(PATH, json=REGISTRATION)
    origin = signed_in.headers.pop("Origin")
    csrf = signed_in.headers.pop("X-CSRF-Token")
    origins = (
        []
        if kind == "missing_origin"
        else [("Origin", "http://attacker.example" if kind == "wrong_origin" else origin)]
    )
    tokens = (
        []
        if kind == "missing_csrf"
        else [("X-CSRF-Token", "wrong" if kind == "wrong_csrf" else csrf)]
    )
    if kind == "duplicate_origin":
        origins *= 2
    if kind == "duplicate_csrf":
        tokens *= 2
    body = (
        {**REGISTRATION, "scope_key": "other", "scope_id": "scope:other"}
        if method == "post"
        else {"expected_configuration_version": 1, "enabled": False}
    )
    response = getattr(signed_in, method)(
        PATH if method == "post" else PATH + "/knowledge", json=body, headers=origins + tokens
    )
    assert_error(response, 403, "ORIGIN_REJECTED" if "origin" in kind else "CSRF_REJECTED")
    assert "access-control-allow-origin" not in response.headers
    with Session(migrated_engine) as session:
        assert session.get(KnowledgeScope, "knowledge").enabled
        assert session.get(KnowledgeScope, "knowledge").configuration_version == 1
    assert counts(migrated_engine) == (1, 1, 0)


@pytest.mark.parametrize(
    "changes",
    [
        {"enabled": "true"},
        {"enabled": 1},
        {"enabled": None},
        {"scope_key": "Bad-Scope"},
        {"vault_id": "private/invalid"},
        {"relative_dir": "../private-note"},
        {"relative_dir": "/private-note"},
        {"relative_dir": "a//b"},
        {"relative_dir": "a\\b"},
        {"relative_dir": "a\u0000b"},
        {"relative_dir": "\ud800"},
        {"relative_dir": "a" * 513},
        {"extra": "private-note"},
    ],
)
def test_registration_input_is_strict_and_not_echoed(signed_in, migrated_engine, changes):
    response = signed_in.post(
        PATH,
        content=json.dumps({**REGISTRATION, **changes}),
        headers={"Content-Type": "application/json"},
    )
    assert_error(response, 422, "INVALID_INPUT")
    assert "private-note" not in response.text and "private/invalid" not in response.text
    assert "detail" not in response.json()
    assert counts(migrated_engine) == (0, 0, 0)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"enabled": False},
        {"expected_configuration_version": 1},
        {"expected_configuration_version": True, "enabled": False},
        {"expected_configuration_version": "1", "enabled": False},
        {"expected_configuration_version": 0, "enabled": False},
        {"expected_configuration_version": 2**63, "enabled": False},
        {"expected_configuration_version": 1, "enabled": None},
        {"expected_configuration_version": 1, "relative_dir": None},
        {"expected_configuration_version": 1, "scope_id": "private:replacement"},
    ],
)
def test_patch_rejects_invalid_version_null_empty_and_identity_changes(
    signed_in, migrated_engine, body
):
    signed_in.post(PATH, json=REGISTRATION)
    response = signed_in.patch(PATH + "/knowledge", json=body)
    assert_error(response, 422, "INVALID_INPUT")
    with Session(migrated_engine) as session:
        assert session.get(KnowledgeScope, "knowledge").configuration_version == 1


@pytest.mark.parametrize(
    "body,status,code",
    [
        ('{"scope_key":"knowledge","scope_key":"other"}', 422, "INVALID_INPUT"),
        ("[1]", 422, "INVALID_INPUT"),
        ("{", 422, "INVALID_INPUT"),
        ('{"enabled":NaN}', 422, "INVALID_INPUT"),
        (" " * 4097, 413, "INPUT_TOO_LARGE"),
    ],
)
def test_json_boundary_errors_are_safe(signed_in, migrated_engine, body, status, code):
    response = signed_in.post(PATH, content=body, headers={"Content-Type": "application/json"})
    assert_error(response, status, code)
    assert counts(migrated_engine) == (0, 0, 0)


def test_media_type_schema_and_database_failures(signed_in, migrated_engine, monkeypatch):
    assert_error(
        signed_in.post(PATH, content="private-note", headers={"Content-Type": "text/plain"}),
        415,
        "JSON_REQUIRED",
    )
    with migrated_engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num='future_revision'"))
    assert_error(signed_in.get(PATH), 503, "SCHEMA_NOT_READY")
    assert_error(signed_in.post(PATH, json=REGISTRATION), 503, "SCHEMA_NOT_READY")
    monkeypatch.setattr(
        signed_in.app.state.database, "readiness_code", lambda: "DATABASE_UNAVAILABLE"
    )
    assert_error(signed_in.get(PATH), 503, "DATABASE_UNAVAILABLE")


@pytest.mark.parametrize("invalid", ["malformed", "expired", "version", "logout", "reset"])
def test_invalidated_sessions_cannot_read_or_write(signed_in, migrated_engine, invalid):
    token = signed_in.cookies["pla_session"]
    if invalid == "malformed":
        signed_in.cookies.clear()
        signed_in.cookies.set("pla_session", "malformed")
    elif invalid in {"expired", "version"}:
        with migrated_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE admin_sessions SET created_at=clock_timestamp()-interval '8 days', "
                    "expires_at=clock_timestamp()-interval '1 day'"
                )
                if invalid == "expired"
                else text("UPDATE admin_credentials SET credential_version=credential_version+1")
            )
    elif invalid == "logout":
        logout(migrated_engine, token, signed_in.headers["X-CSRF-Token"])
    else:
        reset_password(migrated_engine, "new-test-only-scope-password")
    assert_error(signed_in.get(PATH), 401, "AUTH_REQUIRED")
    assert_error(signed_in.post(PATH, json=REGISTRATION), 401, "AUTH_REQUIRED")
    assert counts(migrated_engine) == (0, 0, 0)


def test_session_expiring_during_change_rolls_back_all_writes(
    signed_in, migrated_engine, monkeypatch
):
    original = api.register_scope

    def expire_after_insert(session, *args, **kwargs):
        scope = original(session, *args, **kwargs)
        row = session.scalar(select(AdminSession))
        row.created_at -= timedelta(days=8)
        row.expires_at = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
        session.flush()
        return scope

    monkeypatch.setattr(api, "register_scope", expire_after_insert)
    assert_error(signed_in.post(PATH, json=REGISTRATION), 401, "AUTH_REQUIRED")
    assert counts(migrated_engine) == (0, 0, 0)
    assert signed_in.get("/api/v1/auth/session").json()["authenticated"]


def test_database_failure_rolls_back_and_never_leaks_input(
    signed_in, migrated_engine, monkeypatch, capsys
):
    original = api.register_scope

    def fail_after_insert(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.execute(
            text("SELECT CAST(:private AS INTEGER)"), {"private": "private-test-only-note"}
        )

    monkeypatch.setattr(api, "register_scope", fail_after_insert)
    assert_error(signed_in.post(PATH, json=REGISTRATION), 503, "DATABASE_UNAVAILABLE")
    assert counts(migrated_engine) == (0, 0, 0)
    assert "private-test-only-note" not in capsys.readouterr().out


@pytest.mark.parametrize("operation", ["register", "patch"])
def test_concurrent_configuration_requests_have_one_winner(signed_in, migrated_engine, operation):
    if operation == "patch":
        signed_in.post(PATH, json=REGISTRATION)
    barrier = Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        if operation == "register":
            return signed_in.post(PATH, json=REGISTRATION).status_code
        return signed_in.patch(
            PATH + "/knowledge", json={"expected_configuration_version": 1, "enabled": False}
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: attempt(), range(2)))
    assert sorted(results) == ([201, 409] if operation == "register" else [200, 409])
    assert counts(migrated_engine) == (1, 1, 0)


@pytest.mark.parametrize("revoke", ["logout", "reset"])
def test_change_holds_authentication_locks_until_commit(
    signed_in, migrated_engine, monkeypatch, revoke
):
    entered, release = Event(), Event()
    original = api.register_scope

    def pause(session, *args, **kwargs):
        scope = original(session, *args, **kwargs)
        entered.set()
        assert release.wait(5), "Scope change was not released"
        return scope

    monkeypatch.setattr(api, "register_scope", pause)
    engine = signed_in.app.state.database.engine
    with ThreadPoolExecutor(max_workers=2) as executor:
        changing = executor.submit(signed_in.post, PATH, json=REGISTRATION)
        try:
            assert entered.wait(5)
            revoking = (
                executor.submit(
                    logout,
                    engine,
                    signed_in.cookies["pla_session"],
                    signed_in.headers["X-CSRF-Token"],
                )
                if revoke == "logout"
                else executor.submit(reset_password, engine, "new-test-only-scope-password")
            )
            wait_for_auth_lock(
                migrated_engine,
                revoking,
                "admin_sessions" if revoke == "logout" else "admin_credentials",
            )
        finally:
            release.set()
        assert changing.result(timeout=5).status_code == 201
        revoking.result(timeout=5)
    assert_error(signed_in.get(PATH), 401, "AUTH_REQUIRED")
    assert counts(migrated_engine) == (1, 1, 0)


@pytest.mark.parametrize("revoke", ["logout", "reset"])
def test_change_waiting_behind_revocation_cannot_write(signed_in, migrated_engine, revoke):
    digest = sha256(signed_in.cookies["pla_session"].encode()).digest()
    with migrated_engine.begin() as blocker, ThreadPoolExecutor(max_workers=1) as executor:
        if revoke == "reset":
            blocker.execute(select(AdminCredential).with_for_update())
        else:
            blocker.execute(select(AdminSession).with_for_update())
        future = executor.submit(signed_in.post, PATH, json=REGISTRATION)
        try:
            wait_for_auth_lock(
                migrated_engine,
                future,
                "admin_credentials" if revoke == "reset" else "admin_sessions",
            )
            if revoke == "reset":
                blocker.execute(
                    text("UPDATE admin_credentials SET credential_version=credential_version+1")
                )
            blocker.execute(
                text("DELETE FROM admin_sessions WHERE token_hash=:digest"), {"digest": digest}
            )
            blocker.commit()
        finally:
            blocker.rollback()
        assert_error(future.result(timeout=5), 401, "AUTH_REQUIRED")
    assert counts(migrated_engine) == (0, 0, 0)
