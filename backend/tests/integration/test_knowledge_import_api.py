from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Event
from uuid import uuid4

import pytest
from knowledge_helpers import SCOPE, assert_error, encoded_export, example_document, metadata_for
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from personal_learning_app import knowledge_imports
from personal_learning_app.api import knowledge as api
from personal_learning_app.auth import AdminSession, logout, reset_password
from personal_learning_app.knowledge import ExportValidationError
from personal_learning_app.knowledge_models import (
    KnowledgeClaim,
    KnowledgeClaimVersion,
    KnowledgeImport,
    KnowledgeScope,
    KnowledgeSourceSnapshot,
    KnowledgeVerification,
)

pytestmark = pytest.mark.integration
PATH = "/api/v1/knowledge/imports"
SCOPES = "/api/v1/knowledge/scopes"


@pytest.fixture
def import_client(signed_in):
    response = signed_in.post(SCOPES, json=SCOPE.model_dump())
    assert response.status_code == 201
    return signed_in


def document(revision=42, *, empty=False):
    value = example_document("knowledge-r43" if empty else "knowledge-r42")
    value.update(manifest_id=f"knowledge-r{revision}", export_revision=revision)
    return value


def publish(client, value):
    folder = client.app.state.settings.knowledge_export_dir / SCOPE.relative_dir
    folder.mkdir(parents=True, exist_ok=True)
    raw, meta = encoded_export(value)
    name = value["manifest_id"]
    manifest = folder / f"{name}.json"
    metadata = folder / f"{name}.meta.json"
    manifest.write_bytes(raw)
    metadata.write_bytes(meta)
    return manifest, metadata


def post(client, manifest_id="knowledge-r42"):
    return client.post(PATH, json={"manifest_id": manifest_id})


def scope_state(engine):
    with Session(engine) as session:
        row = session.get(KnowledgeScope, "knowledge")
        return row.sync_state, row.requires_new_revision, row.current_import_id, row.lease_token


def storage_counts(engine):
    with Session(engine) as session:
        return tuple(
            session.scalar(select(func.count()).select_from(model))
            for model in (
                KnowledgeImport,
                KnowledgeClaim,
                KnowledgeClaimVersion,
                KnowledgeSourceSnapshot,
                KnowledgeVerification,
            )
        )


def seed(client):
    publish(client, document())
    result = post(client)
    assert result.status_code == 201, result.text
    return result.json()


def test_applied_noop_and_read_only_history(import_client, migrated_engine, monkeypatch):
    first = seed(import_client)
    assert first["outcome"] == "APPLIED" and first["export_revision"] == 42
    assert first["scope_id"] == SCOPE.scope_id and first["vault_id"] == SCOPE.vault_id
    assert first["follow_up_status"] == "NOT_REQUIRED" and first["sync_state"] == "READY"
    assert first["changes"]["claims"] == {"added": 1, "changed": 0, "deactivated": 0}
    repeat = post(import_client)
    assert repeat.status_code == 200
    assert repeat.json()["outcome"] == "NOOP" and repeat.json()["changes"] == {}
    assert repeat.json()["import_id"] == first["import_id"]
    assert repeat.json()["head"] == first["head"]
    before = storage_counts(migrated_engine)
    expected_state = scope_state(migrated_engine)
    with Session(migrated_engine) as session:
        token_hash = sha256(import_client.cookies["pla_session"].encode()).digest()
        auth_row = session.get(AdminSession, token_hash)
        expiry, csrf = auth_row.expires_at, auth_row.csrf_token

    def no_io(*args, **kwargs):
        pytest.fail("History lookup must not start import or read files")

    for name in ("load_export", "start_import", "finish_import", "fail_import"):
        monkeypatch.setattr(api, name, no_io)
    import_client.headers.pop("Origin")
    import_client.headers.pop("X-CSRF-Token")
    for _ in range(2):
        response = import_client.get(PATH + "/" + first["import_id"])
        assert response.status_code == 200 and response.json() == first
        assert response.headers["cache-control"] == "no-store"
        assert "set-cookie" not in response.headers
        for private in (
            import_client.cookies["pla_session"],
            csrf,
            "lease_token",
            "statement",
            "excerpt",
            "source_path",
        ):
            assert private not in response.text
    assert storage_counts(migrated_engine) == before
    assert scope_state(migrated_engine) == expected_state
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, token_hash).expires_at == expiry


def test_empty_full_and_old_replay_preserve_latest_head(import_client, migrated_engine):
    first = seed(import_client)
    publish(import_client, document(43, empty=True))
    empty = post(import_client, "knowledge-r43")
    assert empty.status_code == 201
    assert empty.json()["changes"]["claims"]["deactivated"] == 1
    replay = post(import_client)
    assert replay.status_code == 200 and replay.json()["import_id"] == first["import_id"]
    assert replay.json()["head"]["import_id"] == empty.json()["import_id"]
    historical = import_client.get(PATH + "/" + first["import_id"]).json()
    assert historical["changes"] == first["changes"]
    assert historical["head"] == empty.json()["head"]
    with Session(migrated_engine) as session:
        claim = session.get(KnowledgeClaim, (SCOPE.vault_id, "claim:demo:ready-only"))
        assert not claim.active and claim.owner_scope_key is None
        assert str(claim.current_import_id) == first["import_id"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"manifest_id": None},
        {"manifest_id": 42},
        {"manifest_id": "../private-note"},
        {"manifest_id": "/private-note"},
        {"manifest_id": "knowledge-r42.json"},
        {"manifest_id": "knowledge-r42\n"},
        {"manifest_id": "knowledge-r42", "path": "/private-note"},
        {"manifest_id": "knowledge-r42", "snapshot": {}},
    ],
)
def test_request_accepts_only_manifest_id(import_client, migrated_engine, body):
    assert_error(import_client.post(PATH, json=body), 422, "INVALID_INPUT")
    assert scope_state(migrated_engine) == ("EMPTY", False, None, None)
    assert storage_counts(migrated_engine) == (0, 0, 0, 0, 0)


def test_json_media_type_and_size_reject_before_lease(import_client, migrated_engine):
    for raw, media, status, code in (
        (
            '{"manifest_id":"knowledge-r42","manifest_id":"knowledge-r43"}',
            "application/json",
            422,
            "INVALID_INPUT",
        ),
        ('["knowledge-r42"]', "application/json", 422, "INVALID_INPUT"),
        (" " * 4097, "application/json", 413, "INPUT_TOO_LARGE"),
        ("private-note", "text/plain", 415, "JSON_REQUIRED"),
    ):
        response = import_client.post(PATH, content=raw, headers={"Content-Type": media})
        assert_error(response, status, code)
        assert "private-note" not in response.text
    assert scope_state(migrated_engine) == ("EMPTY", False, None, None)


def test_authentication_and_bearer_rejection(knowledge_client, migrated_engine):
    identifier = str(uuid4())
    assert_error(post(knowledge_client), 401, "AUTH_REQUIRED")
    assert_error(knowledge_client.get(PATH + "/" + identifier), 401, "AUTH_REQUIRED")
    knowledge_client.headers["Authorization"] = "Bearer private-import-token"
    assert_error(post(knowledge_client), 403, "SCOPE_FORBIDDEN")
    assert_error(knowledge_client.get(PATH + "/" + identifier), 403, "SCOPE_FORBIDDEN")
    with Session(migrated_engine) as session:
        assert session.scalar(select(func.count()).select_from(KnowledgeScope)) == 0


@pytest.mark.parametrize(
    "kind",
    [
        "missing_origin",
        "wrong_origin",
        "duplicate_origin",
        "missing_csrf",
        "wrong_csrf",
        "duplicate_csrf",
        "mixed_auth",
    ],
)
def test_import_requires_origin_csrf_and_unambiguous_auth(import_client, migrated_engine, kind):
    origin = import_client.headers.pop("Origin")
    csrf = import_client.headers.pop("X-CSRF-Token")
    headers = []
    if kind != "missing_origin":
        headers.append(("Origin", "http://attacker.example" if kind == "wrong_origin" else origin))
    if kind == "duplicate_origin":
        headers *= 2
    if kind != "missing_csrf":
        headers.append(("X-CSRF-Token", "wrong" if kind == "wrong_csrf" else csrf))
    if kind == "duplicate_csrf":
        headers.append(("X-CSRF-Token", csrf))
    if kind == "mixed_auth":
        headers.append(("Authorization", "Bearer private-import-token"))
    response = import_client.post(PATH, json={"manifest_id": "knowledge-r42"}, headers=headers)
    code = (
        "AMBIGUOUS_AUTH"
        if kind == "mixed_auth"
        else "ORIGIN_REJECTED"
        if "origin" in kind
        else "CSRF_REJECTED"
    )
    assert_error(response, 403, code)
    assert scope_state(migrated_engine) == ("EMPTY", False, None, None)


def test_unregistered_and_disabled_scope_never_read_files(
    import_client, migrated_engine, monkeypatch
):
    def no_io(*args, **kwargs):
        pytest.fail("Rejected scope must not read files")

    monkeypatch.setattr(api, "load_export", no_io)
    assert_error(post(import_client, "missing-r42"), 404, "SCOPE_NOT_FOUND")
    assert (
        import_client.patch(
            SCOPES + "/knowledge", json={"expected_configuration_version": 1, "enabled": False}
        ).status_code
        == 200
    )
    assert_error(post(import_client), 409, "SCOPE_DISABLED")
    assert scope_state(migrated_engine) == ("EMPTY", False, None, None)


@pytest.mark.parametrize(
    "kind,status,code",
    [
        ("missing", 404, "MANIFEST_NOT_FOUND"),
        ("hash", 422, "HASH_MISMATCH"),
        ("json", 422, "EXPORT_INVALID"),
        ("schema", 422, "UNSUPPORTED_SCHEMA"),
        ("scope", 422, "EXPORT_INVALID"),
        ("symlink", 422, "EXPORT_INVALID"),
        ("large", 413, "INPUT_TOO_LARGE"),
    ],
)
def test_file_errors_preserve_history_and_block_scope(
    import_client, migrated_engine, kind, status, code, capsys
):
    first = seed(import_client)
    value = document(43)
    if kind == "schema":
        value["schema_version"] = 2
    if kind == "scope":
        value["scope_id"] = "scope:private:other"
    manifest, metadata = publish(import_client, value)
    if kind == "missing":
        manifest.unlink()
    elif kind == "hash":
        manifest.write_bytes(manifest.read_bytes() + b" ")
    elif kind == "json":
        raw = b'{"private-test-only-note":'
        manifest.write_bytes(raw)
        metadata.write_bytes(metadata_for(raw, "knowledge-r43"))
    elif kind == "symlink":
        manifest.unlink()
        manifest.symlink_to(manifest.parent / "knowledge-r42.json")
    elif kind == "large":
        manifest.write_bytes(b" " * (8 * 1024 * 1024 + 1))
    response = post(import_client, "knowledge-r43")
    assert_error(response, status, code)
    state = scope_state(migrated_engine)
    assert (
        state[:2] == ("BLOCKED", True) and str(state[2]) == first["import_id"] and state[3] is None
    )
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)
    output = capsys.readouterr().out
    for private in ("private-test-only-note", "scope:private:other", str(manifest.parent)):
        assert private not in response.text
        assert private not in output


def test_failed_new_export_requires_new_success_not_head_noop(import_client, migrated_engine):
    first = seed(import_client)
    assert_error(post(import_client, "knowledge-r43"), 404, "MANIFEST_NOT_FOUND")
    repeat = post(import_client)
    assert repeat.status_code == 200 and repeat.json()["sync_state"] == "BLOCKED"
    assert repeat.json()["requires_new_revision"] and repeat.json()["head"] == first["head"]
    publish(import_client, document(43))
    assert post(import_client, "knowledge-r43").json()["sync_state"] == "READY"
    assert storage_counts(migrated_engine)[0] == 2


def test_current_head_repair_and_historical_missing_file_have_distinct_effects(
    import_client, migrated_engine
):
    first = seed(import_client)
    folder = import_client.app.state.settings.knowledge_export_dir / SCOPE.relative_dir
    (folder / "knowledge-r42.json").unlink()
    assert_error(post(import_client), 404, "MANIFEST_NOT_FOUND")
    assert scope_state(migrated_engine)[:2] == ("BLOCKED", False)
    publish(import_client, document())
    assert post(import_client).json()["sync_state"] == "READY"
    publish(import_client, document(43))
    latest = post(import_client, "knowledge-r43").json()
    (folder / "knowledge-r42.json").unlink()
    assert_error(post(import_client), 404, "MANIFEST_NOT_FOUND")
    assert scope_state(migrated_engine)[:2] == ("READY", False)
    assert import_client.get(PATH + "/" + first["import_id"]).json()["head"] == latest["head"]


@pytest.mark.parametrize(
    "kind,code",
    [
        ("manifest", "MANIFEST_CONFLICT"),
        ("revision", "REVISION_CONFLICT"),
        ("stale", "STALE_REVISION"),
        ("verification", "VERIFICATION_CONFLICT"),
        ("source", "EXPORT_INVALID"),
        ("ownership", "SCOPE_OWNERSHIP_CONFLICT"),
    ],
)
def test_business_conflicts_map_to_http_and_preserve_head(
    import_client, migrated_engine, kind, code
):
    first = seed(import_client)
    value = document(41 if kind == "stale" else 43)
    if kind == "manifest":
        value = document()
        value["concepts"][0]["importance"] = 4
    elif kind == "revision":
        value = document()
        value["manifest_id"] = "knowledge-copy42"
    elif kind == "verification":
        value["claims"][0]["verification"]["status"] = "CONTRADICTED"
    elif kind == "source":
        value["source_snapshots"][0]["source_content_hash"] = "0" * 64
    elif kind == "ownership":
        assert (
            import_client.post(
                SCOPES, json={**SCOPE.model_dump(), "scope_key": "other", "scope_id": "scope:other"}
            ).status_code
            == 201
        )
        value.update(manifest_id="other-r42", scope_id="scope:other", export_revision=42)
    publish(import_client, value)
    assert_error(post(import_client, value["manifest_id"]), 422 if kind == "source" else 409, code)
    assert str(scope_state(migrated_engine)[2]) == first["import_id"]
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)
    if kind == "stale":
        assert scope_state(migrated_engine)[:2] == ("READY", False)


def test_file_phase_releases_connections_and_duplicate_request_is_busy(
    import_client, migrated_engine, monkeypatch
):
    publish(import_client, document())
    original = api.load_export
    entered, release = Event(), Event()
    engine = import_client.app.state.database.engine

    def pause(*args, **kwargs):
        assert engine.pool.checkedout() == 0
        assert scope_state(migrated_engine)[:2] == ("SYNCING", True)
        entered.set()
        assert release.wait(5), "File reader was not released"
        return original(*args, **kwargs)

    monkeypatch.setattr(api, "load_export", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(post, import_client)
        try:
            assert entered.wait(5)
            assert_error(post(import_client), 409, "IMPORT_IN_PROGRESS")
            assert import_client.get(SCOPES).json()["scopes"][0]["sync_state"] == "SYNCING"
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 201


@pytest.mark.parametrize("kind", ["logout", "reset", "expired"])
def test_authentication_revoked_during_file_read_cannot_commit(
    import_client, migrated_engine, monkeypatch, kind
):
    first = seed(import_client)
    publish(import_client, document(43))
    original = api.load_export
    engine = import_client.app.state.database.engine
    token, csrf = import_client.cookies["pla_session"], import_client.headers["X-CSRF-Token"]

    def revoke(*args, **kwargs):
        validated = original(*args, **kwargs)
        assert engine.pool.checkedout() == 0
        if kind == "logout":
            logout(engine, token, csrf)
        elif kind == "reset":
            reset_password(engine, "new-test-only-import-password")
        else:
            with migrated_engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE admin_sessions SET created_at=clock_timestamp()-interval '8 days', "
                        "expires_at=clock_timestamp()-interval '1 day'"
                    )
                )
        return validated

    def no_cleanup(*args, **kwargs):
        pytest.fail("Authentication failure must not write a new sync state")

    monkeypatch.setattr(api, "load_export", revoke)
    monkeypatch.setattr(api, "fail_import", no_cleanup)
    assert_error(post(import_client, "knowledge-r43"), 401, "AUTH_REQUIRED")
    state = scope_state(migrated_engine)
    assert state[:2] == ("SYNCING", True) and str(state[2]) == first["import_id"]
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)


@pytest.mark.parametrize("phase", ["start", "finish"])
def test_commit_time_expiry_rolls_back_phase_changes(
    import_client, migrated_engine, monkeypatch, phase
):
    first = seed(import_client)
    publish(import_client, document(43))
    original = getattr(api, phase + "_import")

    def expire(session, *args, **kwargs):
        result = original(session, *args, **kwargs)
        row = session.scalar(select(AdminSession))
        row.created_at -= timedelta(days=8)
        row.expires_at = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
        session.flush()
        return result

    monkeypatch.setattr(api, phase + "_import", expire)
    assert_error(post(import_client, "knowledge-r43"), 401, "AUTH_REQUIRED")
    expected = ("READY", False) if phase == "start" else ("SYNCING", True)
    assert scope_state(migrated_engine)[:2] == expected
    assert str(scope_state(migrated_engine)[2]) == first["import_id"]
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)
    assert import_client.get("/api/v1/auth/session").json()["authenticated"]


@pytest.mark.parametrize("manifest_id", ["knowledge-r42", "knowledge-r43"])
def test_import_lease_expiry_during_final_authentication_rolls_back(
    import_client, migrated_engine, monkeypatch, manifest_id
):
    first = seed(import_client)
    publish(import_client, document(43))
    monkeypatch.setattr(knowledge_imports, "IMPORT_LEASE", timedelta(seconds=2))
    original_finish, original_admin = api.finish_import, api._admin
    completed_ticket = None

    def finish(session, ticket, validated):
        nonlocal completed_ticket
        result = original_finish(session, ticket, validated)
        completed_ticket = ticket
        return result

    def check_admin(request, session, **kwargs):
        original_admin(request, session, **kwargs)
        if completed_ticket is not None:
            session.execute(select(func.pg_sleep(2)))
            assert session.scalar(select(func.clock_timestamp())) >= completed_ticket.expires_at

    monkeypatch.setattr(api, "finish_import", finish)
    monkeypatch.setattr(api, "_admin", check_admin)
    assert_error(post(import_client, manifest_id), 409, "IMPORT_REPLACED")
    state = scope_state(migrated_engine)
    assert state[:2] == ("BLOCKED", manifest_id == "knowledge-r43")
    assert str(state[2]) == first["import_id"] and state[3] is None
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)
    with Session(migrated_engine) as session:
        assert session.get(KnowledgeScope, "knowledge").last_error_code == "IMPORT_REPLACED"


@pytest.mark.parametrize("change_path", [False, True])
def test_configuration_changed_during_read_fences_old_result(
    import_client, migrated_engine, monkeypatch, change_path
):
    first = seed(import_client)
    publish(import_client, document(43))
    original = api.load_export

    def change(*args, **kwargs):
        validated = original(*args, **kwargs)
        assert (
            import_client.patch(
                SCOPES + "/knowledge", json={"expected_configuration_version": 1, "enabled": False}
            ).status_code
            == 200
        )
        if change_path:
            assert (
                import_client.patch(
                    SCOPES + "/knowledge",
                    json={"expected_configuration_version": 2, "relative_dir": "other"},
                ).status_code
                == 200
            )
            assert (
                import_client.patch(
                    SCOPES + "/knowledge",
                    json={"expected_configuration_version": 3, "enabled": True},
                ).status_code
                == 200
            )
        return validated

    monkeypatch.setattr(api, "load_export", change)
    assert_error(post(import_client, "knowledge-r43"), 409, "IMPORT_REPLACED")
    state = scope_state(migrated_engine)
    assert (
        state[:2] == ("BLOCKED", True) and str(state[2]) == first["import_id"] and state[3] is None
    )
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)


@pytest.mark.parametrize("file_error", [False, True])
def test_expired_request_cannot_overwrite_replacement_success(
    import_client, migrated_engine, monkeypatch, file_error
):
    seed(import_client)
    publish(import_client, document(43))
    publish(import_client, document(44))
    original = api.load_export
    entered, release = Event(), Event()

    def pause(*args, **kwargs):
        validated = original(*args, **kwargs)
        if kwargs["manifest_id"] == "knowledge-r43":
            entered.set()
            assert release.wait(5), "Old file reader was not released"
            if file_error:
                raise ExportValidationError("HASH_MISMATCH")
        return validated

    monkeypatch.setattr(api, "load_export", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        old = executor.submit(post, import_client, "knowledge-r43")
        try:
            assert entered.wait(5)
            with migrated_engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE knowledge_scopes SET "
                        "lease_expires_at=clock_timestamp()-interval '1 second'"
                    )
                )
            current = post(import_client, "knowledge-r44")
            assert current.status_code == 201
        finally:
            release.set()
        assert_error(
            old.result(timeout=5),
            422 if file_error else 409,
            "HASH_MISMATCH" if file_error else "IMPORT_REPLACED",
        )
    assert str(scope_state(migrated_engine)[2]) == current.json()["import_id"]
    assert scope_state(migrated_engine)[:2] == ("READY", False)
    assert storage_counts(migrated_engine) == (2, 1, 2, 1, 1)


def test_database_failure_after_writes_rolls_back_and_records_failure(
    import_client, migrated_engine, monkeypatch, capsys
):
    first = seed(import_client)
    publish(import_client, document(43))
    original = api.finish_import

    def fail_after_write(session, *args, **kwargs):
        original(session, *args, **kwargs)
        session.execute(
            text("SELECT CAST(:private AS INTEGER)"), {"private": "private-test-only-import-note"}
        )

    monkeypatch.setattr(api, "finish_import", fail_after_write)
    response = post(import_client, "knowledge-r43")
    assert_error(response, 503, "DATABASE_UNAVAILABLE")
    assert scope_state(migrated_engine)[:2] == ("BLOCKED", True)
    assert str(scope_state(migrated_engine)[2]) == first["import_id"]
    assert storage_counts(migrated_engine) == (1, 1, 1, 1, 1)
    assert "private-test-only-import-note" not in response.text + capsys.readouterr().out


@pytest.mark.parametrize("database_error", [False, True])
def test_failure_recording_unavailable_keeps_intent(
    import_client, migrated_engine, monkeypatch, database_error, capsys
):
    def invalid_file(*args, **kwargs):
        raise ExportValidationError("HASH_MISMATCH")

    def cannot_record(*args, **kwargs):
        if database_error:
            raise OperationalError("private-import-sql", {}, RuntimeError("private-import-note"))
        raise RuntimeError("private-import-note")

    monkeypatch.setattr(api, "load_export", invalid_file)
    monkeypatch.setattr(api, "fail_import", cannot_record)
    response = post(import_client)
    assert_error(response, 503, "DATABASE_UNAVAILABLE" if database_error else "IMPORT_UNAVAILABLE")
    assert scope_state(migrated_engine)[:2] == ("SYNCING", True)
    assert storage_counts(migrated_engine) == (0, 0, 0, 0, 0)
    assert "private-import-note" not in response.text + capsys.readouterr().out


def test_unexpected_file_error_is_sanitized_and_blocks_scope(
    import_client, migrated_engine, monkeypatch, capsys
):
    def broken(*args, **kwargs):
        raise RuntimeError("private-import-note")

    monkeypatch.setattr(api, "load_export", broken)
    response = post(import_client)
    assert_error(response, 503, "IMPORT_UNAVAILABLE")
    assert scope_state(migrated_engine)[:2] == ("BLOCKED", True)
    assert "private-import-note" not in response.text + capsys.readouterr().out


def test_schema_rechecked_after_file_read_without_business_changes(
    import_client, migrated_engine, monkeypatch
):
    publish(import_client, document())
    original = api.load_export

    def change_schema(*args, **kwargs):
        validated = original(*args, **kwargs)
        with migrated_engine.begin() as connection:
            connection.execute(text("UPDATE alembic_version SET version_num='future_revision'"))
        return validated

    monkeypatch.setattr(api, "load_export", change_schema)
    assert_error(post(import_client), 503, "SCHEMA_NOT_READY")
    assert scope_state(migrated_engine)[:2] == ("SYNCING", True)
    assert storage_counts(migrated_engine) == (0, 0, 0, 0, 0)


def test_missing_invalid_and_revoked_history_requests_are_safe(import_client, migrated_engine):
    assert_error(import_client.get(PATH + "/" + str(uuid4())), 404, "IMPORT_NOT_FOUND")
    response = import_client.get(PATH + "/private-invalid-import-id")
    assert_error(response, 422, "INVALID_INPUT")
    assert "private-invalid-import-id" not in response.text and "detail" not in response.json()
    first = seed(import_client)
    logout(
        import_client.app.state.database.engine,
        import_client.cookies["pla_session"],
        import_client.headers["X-CSRF-Token"],
    )
    response = import_client.get(PATH + "/" + first["import_id"])
    assert_error(response, 401, "AUTH_REQUIRED")
    assert first["manifest_sha256"] not in response.text
