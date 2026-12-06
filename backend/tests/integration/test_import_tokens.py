import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from knowledge_helpers import SCOPE, assert_error, document, encoded_export, publish
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from personal_learning_app import import_auth, import_tokens
from personal_learning_app.api import knowledge as api
from personal_learning_app.auth import initialize_admin, reset_password
from personal_learning_app.import_auth import (
    ImportTokenError,
    issue_import_token,
    list_import_tokens,
    require_import_token,
    revoke_import_token,
)
from personal_learning_app.knowledge import parse_export
from personal_learning_app.knowledge_imports import finish_import, register_scope, start_import
from personal_learning_app.knowledge_models import (
    KnowledgeImport,
    KnowledgeImportToken,
    KnowledgeImportTokenScope,
    KnowledgeScope,
)

pytestmark = pytest.mark.integration
PATH = "/api/v1/knowledge/imports"
COMMAND = [sys.executable, "-m", "personal_learning_app.import_tokens"]


@pytest.fixture
def token_setup(knowledge_client, migrated_engine, tmp_path):
    initialize_admin(migrated_engine, "test-only-import-token-password")
    with Session(migrated_engine) as session, session.begin():
        register_scope(session, SCOPE)
    path = tmp_path / "import.token"
    identifier = issue_import_token(migrated_engine, ["knowledge"], path)
    secret = path.read_text().strip()
    knowledge_client.headers.pop("Origin")
    knowledge_client.headers["Authorization"] = "Bearer " + secret
    return SimpleNamespace(
        client=knowledge_client,
        engine=migrated_engine,
        identifier=identifier,
        secret=secret,
        path=path,
        folder=tmp_path,
    )


def post(setup, manifest_id="knowledge-r42"):
    return setup.client.post(PATH, json={"manifest_id": manifest_id})


def scope_state(engine):
    with Session(engine) as session:
        scope = session.get(KnowledgeScope, "knowledge")
        return (
            scope.sync_state,
            scope.requires_new_revision,
            scope.current_import_id,
            scope.lease_token,
        )


def count(engine, model):
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model))


def wait_for_token_lock(engine):
    deadline = monotonic() + 2
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        while monotonic() < deadline:
            if connection.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname=current_database() AND wait_event_type='Lock' "
                    "AND query LIKE '%knowledge_import_tokens%'"
                )
            ):
                return
            sleep(0.02)
    pytest.fail("Token lock wait was not observed")


def test_issue_stores_only_digest_and_private_file_and_list_is_safe(token_setup):
    setup = token_setup
    assert len(setup.secret) == 54 and setup.secret.startswith("pla_import_")
    assert setup.path.stat().st_mode & 0o777 == 0o600
    assert setup.path.read_text() == setup.secret + "\n"
    with Session(setup.engine) as session:
        row = session.get(KnowledgeImportToken, setup.identifier)
        assert row.token_hash == sha256(setup.secret.encode()).digest()
        assert row.revoked_at is None
        assert session.get(KnowledgeImportTokenScope, (row.id, "knowledge")) is not None
    listed = list_import_tokens(setup.engine)
    assert listed[0]["token_id"] == str(setup.identifier) and listed[0]["scopes"] == ["knowledge"]
    assert setup.secret not in json.dumps(listed) and "token_hash" not in json.dumps(listed)


def test_bearer_applied_noop_and_password_reset_keeps_token(token_setup, capsys):
    setup = token_setup
    publish(setup.client, document())
    first = post(setup)
    assert first.status_code == 201 and first.json()["outcome"] == "APPLIED"
    assert "set-cookie" not in first.headers and first.headers["cache-control"] == "no-store"
    reset_password(setup.engine, "replacement-import-token-password")
    repeat = post(setup)
    assert repeat.status_code == 200 and repeat.json()["outcome"] == "NOOP"
    assert repeat.json()["import_id"] == first.json()["import_id"]
    assert setup.secret not in first.text + repeat.text + capsys.readouterr().out


@pytest.mark.parametrize("kind", ["unknown", "revoked", "session", "empty", "basic", "duplicate"])
def test_invalid_credentials_do_not_start_import(token_setup, monkeypatch, kind):
    setup = token_setup
    if kind == "unknown":
        setup.client.headers["Authorization"] = "Bearer pla_import_" + "a" * 43
    elif kind == "revoked":
        assert revoke_import_token(setup.engine, setup.identifier)
    elif kind == "session":
        setup.client.headers["Authorization"] = "Bearer " + "a" * 43
    elif kind == "empty":
        setup.client.headers["Authorization"] = ""
    elif kind == "basic":
        setup.client.headers["Authorization"] = "Basic private-secret"
    else:
        setup.client.headers.pop("Authorization")

    def no_start(*args, **kwargs):
        pytest.fail("Rejected credentials must not create an import lease")

    monkeypatch.setattr(api, "start_import", no_start)
    response = setup.client.post(
        PATH,
        json={"manifest_id": "knowledge-r42"},
        headers=[("Authorization", "Bearer " + setup.secret)] * 2 if kind == "duplicate" else None,
    )
    assert_error(response, 401, "AUTH_REQUIRED")
    assert scope_state(setup.engine) == ("EMPTY", False, None, None)
    assert setup.secret not in response.text and "private-secret" not in response.text


@pytest.mark.parametrize(
    "kind", ["session_cookie", "other_cookie", "empty_cookie", "origin", "empty_origin"]
)
def test_cookie_and_origin_are_forbidden_on_bearer_path(token_setup, kind):
    setup = token_setup
    if "cookie" in kind:
        setup.client.headers["Cookie"] = {
            "session_cookie": "pla_session=private-session",
            "other_cookie": "other=value",
            "empty_cookie": "",
        }[kind]
    else:
        setup.client.headers["Origin"] = (
            "" if kind == "empty_origin" else setup.client.base_url.__str__().rstrip("/")
        )
    assert_error(post(setup), 403, "AMBIGUOUS_AUTH" if "cookie" in kind else "ORIGIN_REJECTED")
    assert scope_state(setup.engine) == ("EMPTY", False, None, None)


@pytest.mark.parametrize(
    "path,method",
    [
        ("/api/v1/knowledge/scopes", "GET"),
        ("/api/v1/knowledge/scopes", "POST"),
        ("/api/v1/knowledge/scopes/knowledge", "PATCH"),
        ("/api/v1/knowledge/imports/00000000-0000-4000-8000-000000000000", "GET"),
        (
            "/api/v1/knowledge/scopes/knowledge/claims/claim:demo/eligibility?objective=RECALL",
            "GET",
        ),
    ],
)
def test_token_cannot_authorize_management_or_history(token_setup, path, method):
    response = token_setup.client.request(method, path, json={})
    assert_error(response, 403, "SCOPE_FORBIDDEN")


def test_token_does_not_create_admin_session(token_setup):
    response = token_setup.client.get("/api/v1/auth/session")
    assert response.status_code == 200 and not response.json()["authenticated"]
    assert "set-cookie" not in response.headers


def test_scope_grants_are_checked_before_lookup_or_file_access(token_setup, monkeypatch):
    setup = token_setup
    with Session(setup.engine) as session, session.begin():
        register_scope(
            session, SCOPE.model_copy(update={"scope_key": "other", "scope_id": "scope:other"})
        )

    def no_read(*args, **kwargs):
        pytest.fail("Forbidden scope must not start import")

    monkeypatch.setattr(api, "start_import", no_read)
    for manifest_id in ("other-r42", "missing-r42"):
        assert_error(post(setup, manifest_id), 403, "SCOPE_FORBIDDEN")
    assert count(setup.engine, KnowledgeImport) == 0


def test_token_may_grant_multiple_registered_scopes(token_setup):
    setup = token_setup
    with Session(setup.engine) as session, session.begin():
        register_scope(
            session, SCOPE.model_copy(update={"scope_key": "other", "scope_id": "scope:other"})
        )
    path = setup.folder / "both.token"
    identifier = issue_import_token(setup.engine, ["other", "knowledge"], path)
    setup.client.headers["Authorization"] = "bearer  " + path.read_text().strip()
    publish(setup.client, document())
    assert post(setup).status_code == 201
    value = document(43)
    value.update(
        manifest_id="other-r43", scope_id="scope:other", concepts=[], claims=[], source_snapshots=[]
    )
    publish(setup.client, value)
    assert post(setup, "other-r43").status_code == 201
    assert next(
        row for row in list_import_tokens(setup.engine) if row["token_id"] == str(identifier)
    )["scopes"] == ["knowledge", "other"]


def test_revocation_is_idempotent_and_rejects_future_requests(token_setup):
    setup = token_setup
    assert revoke_import_token(setup.engine, setup.identifier)
    before = list_import_tokens(setup.engine)
    assert not revoke_import_token(setup.engine, setup.identifier)
    assert list_import_tokens(setup.engine) == before
    assert_error(post(setup), 401, "AUTH_REQUIRED")


def test_file_phase_releases_auth_locks_and_revocation_fences_result(token_setup, monkeypatch):
    setup = token_setup
    publish(setup.client, document())
    original = api.load_export

    def revoke_during_read(*args, **kwargs):
        assert setup.client.app.state.database.engine.pool.checkedout() == 0
        value = original(*args, **kwargs)
        assert revoke_import_token(setup.engine, setup.identifier)
        return value

    def no_failure_state(*args, **kwargs):
        pytest.fail("Revoked authentication must not write a failure state")

    monkeypatch.setattr(api, "load_export", revoke_during_read)
    monkeypatch.setattr(api, "fail_import", no_failure_state)
    assert_error(post(setup), 401, "AUTH_REQUIRED")
    state = scope_state(setup.engine)
    assert state[:3] == ("SYNCING", True, None) and state[3] is not None
    assert count(setup.engine, KnowledgeImport) == 0


def test_password_reset_during_file_read_keeps_bearer_authority(token_setup, monkeypatch):
    setup = token_setup
    publish(setup.client, document())
    original = api.load_export

    def reset_during_read(*args, **kwargs):
        assert setup.client.app.state.database.engine.pool.checkedout() == 0
        validated = original(*args, **kwargs)
        reset_password(setup.engine, "reset-during-import-password")
        return validated

    monkeypatch.setattr(api, "load_export", reset_during_read)
    assert post(setup).status_code == 201
    assert list_import_tokens(setup.engine)[0]["revoked_at"] is None


@pytest.mark.parametrize("phase", ["start", "finish"])
def test_commit_time_recheck_rejects_revoked_token_and_rolls_back(token_setup, monkeypatch, phase):
    setup = token_setup
    publish(setup.client, document())
    original = getattr(api, phase + "_import")

    def revoke_in_transaction(session, *args, **kwargs):
        value = original(session, *args, **kwargs)
        row = session.get(KnowledgeImportToken, setup.identifier)
        row.revoked_at = session.scalar(select(func.clock_timestamp()))
        session.flush()
        return value

    monkeypatch.setattr(api, phase + "_import", revoke_in_transaction)
    assert_error(post(setup), 401, "AUTH_REQUIRED")
    assert scope_state(setup.engine)[0] == ("EMPTY" if phase == "start" else "SYNCING")
    assert count(setup.engine, KnowledgeImport) == 0
    assert list_import_tokens(setup.engine)[0]["revoked_at"] is None


def test_final_import_holds_token_lock_until_commit(token_setup, monkeypatch):
    setup = token_setup
    publish(setup.client, document())
    original = api.finish_import
    entered, release, revoking = Event(), Event(), Event()

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(5), "Final transaction was not released"
        return result

    def revoke():
        revoking.set()
        return revoke_import_token(setup.engine, setup.identifier)

    monkeypatch.setattr(api, "finish_import", pause)
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = executor.submit(post, setup)
        try:
            assert entered.wait(5)
            revoked = executor.submit(revoke)
            assert revoking.wait(5)
            wait_for_token_lock(setup.engine)
            assert not revoked.done()
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 201
        assert revoked.result(timeout=5)
    assert_error(post(setup), 401, "AUTH_REQUIRED")
    assert scope_state(setup.engine)[0] == "READY"


@pytest.mark.parametrize("scopes", [[], ["knowledge", "knowledge"], ["missing"], ["../private"]])
def test_invalid_grants_leave_no_file_or_token(token_setup, scopes):
    path = token_setup.folder / "invalid.token"
    with pytest.raises(ImportTokenError):
        issue_import_token(token_setup.engine, scopes, path)
    assert not path.exists() and count(token_setup.engine, KnowledgeImportToken) == 1


def test_admin_must_exist_before_issuing_token(migrated_engine, tmp_path):
    with Session(migrated_engine) as session, session.begin():
        register_scope(session, SCOPE)
    path = tmp_path / "no-admin.token"
    with pytest.raises(ImportTokenError):
        issue_import_token(migrated_engine, ["knowledge"], path)
    assert not path.exists() and count(migrated_engine, KnowledgeImportToken) == 0


@pytest.mark.parametrize("kind", ["existing", "symlink", "public_parent", "relative"])
def test_output_path_is_private_and_never_overwritten(token_setup, kind):
    setup = token_setup
    path = setup.folder / "output.token"
    if kind == "existing":
        path.write_text("existing-file")
    elif kind == "symlink":
        path.symlink_to(setup.path)
    elif kind == "public_parent":
        folder = setup.folder / "public"
        folder.mkdir(mode=0o755)
        folder.chmod(0o755)
        path = folder / "output.token"
    else:
        path = Path("relative.token")
    with pytest.raises((ImportTokenError, OSError)):
        issue_import_token(setup.engine, ["knowledge"], path)
    assert setup.path.read_text() == setup.secret + "\n"
    if kind == "existing":
        assert path.read_text() == "existing-file"
    elif kind == "symlink":
        assert path.is_symlink()
    else:
        assert not path.exists()
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_file_write_failure_rolls_back_and_preserves_private_file(token_setup, monkeypatch):
    setup = token_setup
    path = setup.folder / "failed.token"

    def fail(descriptor):
        raise OSError("private-token-file")

    monkeypatch.setattr(import_auth.os, "fsync", fail)
    with pytest.raises(OSError):
        issue_import_token(setup.engine, ["knowledge"], path)
    assert path.exists() and path.stat().st_mode & 0o777 == 0o600
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_commit_failure_preserves_private_file_and_rolls_back_token(token_setup):
    setup = token_setup
    path = setup.folder / "failed-commit.token"

    def fail(connection):
        raise OperationalError("private-token-sql", {}, RuntimeError("private-token"))

    event.listen(setup.engine, "commit", fail)
    try:
        with pytest.raises(OperationalError):
            issue_import_token(setup.engine, ["knowledge"], path)
    finally:
        event.remove(setup.engine, "commit", fail)
    assert path.exists() and path.stat().st_mode & 0o777 == 0o600
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_cli_failed_issue_reports_retained_file_without_secret_output(
    token_setup, monkeypatch, capsys
):
    setup = token_setup
    path = setup.folder / "failed-cli.token"

    def fail(descriptor):
        raise OSError("private-file-failure")

    monkeypatch.setattr(import_auth.os, "fsync", fail)
    status = import_tokens.main(
        [
            "issue",
            "--scope",
            "knowledge",
            "--output",
            str(path),
        ]
    )
    output = capsys.readouterr()
    assert status == 1 and "발급 파일이 남아 있을 수 있습니다" in output.err
    assert path.exists() and path.stat().st_mode & 0o777 == 0o600
    assert path.read_text().strip() not in output.out + output.err
    assert str(path) not in output.out + output.err
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_cli_issue_list_revoke_without_secret_output(token_setup):
    setup = token_setup
    path = setup.folder / "cli.token"

    def run(*args):
        return subprocess.run(COMMAND + list(args), capture_output=True, text=True, timeout=15)

    issued = run("issue", "--scope", "knowledge", "--output", str(path))
    assert issued.returncode == 0
    secret = path.read_text().strip()
    listed = run("list")
    rows = json.loads(listed.stdout)
    assert listed.returncode == 0 and len(rows) == 2
    identifier = next(row["token_id"] for row in rows if row["token_id"] != str(setup.identifier))
    revoked = run("revoke", identifier)
    assert revoked.returncode == 0
    again = run("revoke", identifier)
    assert again.returncode == 0 and "이미 폐기" in again.stdout
    assert (
        secret
        not in issued.stdout
        + issued.stderr
        + listed.stdout
        + listed.stderr
        + revoked.stdout
        + revoked.stderr
    )
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "arguments",
    [
        ["issue", "--token", "private-argument"],
        ["revoke", "private-argument"],
        ["private-argument"],
    ],
)
def test_cli_invalid_arguments_are_not_echoed(arguments):
    result = subprocess.run(COMMAND + arguments, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and "private-argument" not in result.stdout + result.stderr


def test_cli_requires_ready_schema_before_creating_file(database_engine, tmp_path):
    path = tmp_path / "not-ready.token"
    result = subprocess.run(
        COMMAND + ["issue", "--scope", "knowledge", "--output", str(path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1 and "alembic upgrade head" in result.stderr
    assert not path.exists()


def test_migration_preserves_existing_knowledge_and_auth(
    database_engine, migration_command, monkeypatch
):
    subprocess.run(
        migration_command[:-1] + ["0004_knowledge_storage"], check=True, capture_output=True
    )
    initialize_admin(database_engine, "test-only-token-migration-password")
    with Session(database_engine) as session, session.begin():
        register_scope(session, SCOPE)
        ticket = start_import(session, "knowledge-r42")
    validated = parse_export(
        *encoded_export(document()),
        scope=SCOPE,
        manifest_id=ticket.manifest_id,
        now=ticket.started_at,
    )
    # 이전 스키마 fixture에는 아직 없는 문항/학습 효과 연동을 실행하지 않습니다.
    with monkeypatch.context() as patch:
        patch.setattr(
            "personal_learning_app.quiz_invalidation.invalidate_import_items", lambda *a, **k: None
        )
        with Session(database_engine) as session, session.begin():
            result = finish_import(session, ticket, validated)
    subprocess.run(migration_command, check=True, capture_output=True)
    subprocess.run(migration_command, check=True, capture_output=True)
    assert str(scope_state(database_engine)[2]) == str(result.import_id)
    assert count(database_engine, KnowledgeImport) == 1
    assert count(database_engine, KnowledgeImportToken) == 0


def test_token_authentication_requires_explicit_transaction(token_setup):
    with Session(token_setup.engine) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            require_import_token(session, token_setup.secret, "knowledge")


def test_cleanup_does_not_remove_replaced_output_file(token_setup, monkeypatch):
    setup = token_setup
    path = setup.folder / "replaced.token"

    def replace_then_fail(descriptor):
        path.unlink()
        path.write_text("replacement-file")
        raise OSError("private-file-failure")

    monkeypatch.setattr(import_auth.os, "fsync", replace_then_fail)
    with pytest.raises(OSError):
        issue_import_token(setup.engine, ["knowledge"], path)
    assert path.read_text() == "replacement-file"
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_failed_issue_preserves_file_replaced_after_inode_check(token_setup, monkeypatch):
    setup = token_setup
    path = setup.folder / "racy.token"
    original_stat = import_auth.os.stat
    replaced = False

    def fail(descriptor):
        raise OSError("private-file-failure")

    def stat_then_replace(name, *args, **kwargs):
        nonlocal replaced
        info = original_stat(name, *args, **kwargs)
        directory = kwargs.get("dir_fd")
        if name == path.name and directory is not None:
            import_auth.os.rename(
                name, "original-racy.token", src_dir_fd=directory, dst_dir_fd=directory
            )
            path.write_text("replacement-file")
            replaced = True
        return info

    with monkeypatch.context() as patch:
        patch.setattr(import_auth.os, "fsync", fail)
        patch.setattr(import_auth.os, "stat", stat_then_replace)
        with pytest.raises(OSError):
            issue_import_token(setup.engine, ["knowledge"], path)
    assert path.exists()
    if replaced:
        assert path.read_text() == "replacement-file"
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_private_file_mode_is_explicit_even_with_restrictive_umask(token_setup):
    setup = token_setup
    path = setup.folder / "restricted.token"
    previous = import_auth.os.umask(0o777)
    try:
        issue_import_token(setup.engine, ["knowledge"], path)
    finally:
        import_auth.os.umask(previous)
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "kind", ["short_hash", "duplicate_hash", "revocation_time", "token_fk", "scope_fk"]
)
def test_database_rejects_invalid_token_or_grant(token_setup, kind):
    setup = token_setup
    with pytest.raises(IntegrityError), Session(setup.engine) as session, session.begin():
        if kind == "token_fk":
            session.add(KnowledgeImportTokenScope(token_id=uuid4(), scope_key="knowledge"))
        elif kind == "scope_fk":
            session.add(KnowledgeImportTokenScope(token_id=setup.identifier, scope_key="unknown"))
        else:
            session.add(
                KnowledgeImportToken(
                    id=uuid4(),
                    token_hash=b"short"
                    if kind == "short_hash"
                    else sha256(setup.secret.encode()).digest()
                    if kind == "duplicate_hash"
                    else b"x" * 32,
                    revoked_at=datetime(2000, 1, 1, tzinfo=UTC)
                    if kind == "revocation_time"
                    else None,
                )
            )
        session.flush()
    assert count(setup.engine, KnowledgeImportToken) == 1


def test_revocation_holding_exclusive_lock_prevents_new_import(token_setup):
    setup = token_setup
    with Session(setup.engine) as session, session.begin():
        row = session.scalar(
            select(KnowledgeImportToken)
            .where(KnowledgeImportToken.id == setup.identifier)
            .with_for_update()
        )
        row.revoked_at = session.scalar(select(func.clock_timestamp()))
        session.flush()
        entered = Event()

        def request():
            entered.set()
            return post(setup)

        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(request)
            try:
                assert entered.wait(5)
                wait_for_token_lock(setup.engine)
                assert not pending.done()
            finally:
                session.commit()
            assert_error(pending.result(timeout=5), 401, "AUTH_REQUIRED")
    assert scope_state(setup.engine) == ("EMPTY", False, None, None)
