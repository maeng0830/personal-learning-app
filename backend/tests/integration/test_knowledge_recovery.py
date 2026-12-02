import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from knowledge_helpers import SCOPE, assert_error, document, encoded_export, publish
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from test_admin_cli import run_terminal

from personal_learning_app.api import knowledge as api
from personal_learning_app.auth import reset_password
from personal_learning_app.import_auth import issue_import_token
from personal_learning_app.knowledge import parse_export
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_imports import (
    KnowledgeImportError,
    fail_import,
    finish_import,
    register_scope,
    start_import,
    update_scope,
)
from personal_learning_app.knowledge_models import (
    KnowledgeImportToken,
    KnowledgeImportTokenScope,
    KnowledgeScope,
)
from personal_learning_app.learning_models import Base, GenerationRecipe, LearningUnit
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration
COMMAND = [sys.executable, "-m", "personal_learning_app.recovery"]
IMPORTS = "/api/v1/knowledge/imports"
CLAIM = "claim:demo:ready-only"
SECRET = "pla_import_" + "R" * 43


def database_state(engine):
    with engine.connect() as connection:
        return {
            name: [
                dict(row)
                for row in connection.execute(select(table).order_by(*table.primary_key)).mappings()
            ]
            for name, table in Base.metadata.tables.items()
        }


def seed_restore_data(engine):
    """가짜 지식·여러 동기화 상태·폐기 전후 토큰을 실제 백업 검증에서도 재사용합니다."""
    for key in ("knowledge", "disabled", "empty", "broken", "reading"):
        mapping = (
            SCOPE
            if key == "knowledge"
            else SCOPE.model_copy(
                update={"scope_key": key, "scope_id": f"scope:{key}", "vault_id": f"vault:{key}"}
            )
        )
        with Session(engine) as session, session.begin():
            register_scope(session, mapping)
        if key in {"knowledge", "disabled"}:
            value = document(empty=key != "knowledge")
            value.update(
                manifest_id=f"{key}-r42", scope_id=mapping.scope_id, vault_id=mapping.vault_id
            )
            with Session(engine) as session, session.begin():
                ticket = start_import(session, value["manifest_id"])
            validated = parse_export(
                *encoded_export(value),
                scope=mapping,
                manifest_id=ticket.manifest_id,
                now=ticket.started_at,
            )
            with Session(engine) as session, session.begin():
                finish_import(session, ticket, validated)
                if key == "disabled":
                    update_scope(session, key, expected_configuration_version=1, enabled=False)
        elif key in {"broken", "reading"}:
            with Session(engine) as session, session.begin():
                ticket = start_import(session, f"{key}-r42")
            if key == "broken":
                with Session(engine) as session, session.begin():
                    fail_import(session, ticket, "HASH_MISMATCH")
    with Session(engine) as session, session.begin():
        active, revoked = uuid4(), uuid4()
        session.add_all(
            [
                KnowledgeImportToken(id=active, token_hash=sha256(SECRET.encode()).digest()),
                KnowledgeImportToken(
                    id=revoked, token_hash=sha256(b"previous-test-token").digest()
                ),
            ]
        )
        session.flush()
        session.get(KnowledgeImportToken, revoked).revoked_at = session.get(
            KnowledgeImportToken, revoked
        ).created_at
        session.add_all(
            [
                KnowledgeImportTokenScope(token_id=active, scope_key="knowledge"),
                KnowledgeImportTokenScope(token_id=revoked, scope_key="disabled"),
            ]
        )
        session.add_all(
            [
                LearningUnit(
                    id=UUID(int=4001),
                    vault_id="vault:demo",
                    concept_id="concept:demo:ready",
                    objective="RECALL",
                ),
                GenerationRecipe(
                    id=UUID(int=4002),
                    prior_version="recipe-prior-v1",
                    format="MCQ",
                    objective="RECALL",
                    reasoning_depth=1,
                    context_complexity=1,
                ),
            ]
        )


def assert_prepared_preserves_data(before, after):
    for name, rows in before.items():
        if name == "knowledge_scopes":
            assert after[name] == [
                {
                    **row,
                    "sync_state": "BLOCKED",
                    "requires_new_revision": True,
                    "lease_token": None,
                    "lease_expires_at": None,
                    "lease_manifest_id": None,
                    "lease_previous_state": None,
                    "lease_previous_requires_new_revision": None,
                    "last_error_code": "RESTORE_REQUIRED",
                }
                for row in rows
            ]
        elif name == "knowledge_import_tokens":
            for old, new in zip(rows, after[name], strict=True):
                assert new["revoked_at"] is not None
                assert new == {**old, "revoked_at": new["revoked_at"]}
                if old["revoked_at"] is not None:
                    assert new["revoked_at"] == old["revoked_at"]
                else:
                    assert new["revoked_at"] >= old["created_at"]
        else:
            assert after[name] == rows


def test_preparation_is_atomic_repeatable_and_preserves_every_other_field(
    signed_in, migrated_engine
):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)
    assert prepare_restore(migrated_engine) == {"revoked_tokens": 1, "blocked_scopes": 5}
    after = database_state(migrated_engine)
    assert_prepared_preserves_data(before, after)
    assert prepare_restore(migrated_engine) == {"revoked_tokens": 0, "blocked_scopes": 5}
    assert database_state(migrated_engine) == after


def test_empty_database_without_admin_can_be_prepared(migrated_engine):
    before = database_state(migrated_engine)
    assert prepare_restore(migrated_engine) == {"revoked_tokens": 0, "blocked_scopes": 0}
    assert database_state(migrated_engine) == before


@pytest.mark.parametrize("phase", ["scopes", "commit"])
def test_failure_rolls_back_tokens_and_all_scopes(signed_in, migrated_engine, phase):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)

    def fail_statement(connection, cursor, statement, parameters, context, many):
        if statement.startswith("UPDATE knowledge_scopes"):
            raise RuntimeError("injected restore failure")

    def fail_commit(connection):
        raise RuntimeError("injected commit failure")

    name, listener = (
        ("before_cursor_execute", fail_statement) if phase == "scopes" else ("commit", fail_commit)
    )
    event.listen(migrated_engine, name, listener)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            prepare_restore(migrated_engine)
    finally:
        event.remove(migrated_engine, name, listener)
    assert database_state(migrated_engine) == before


def test_previous_import_ticket_cannot_restore_ready_or_report_late_failure(
    signed_in, migrated_engine
):
    seed_restore_data(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        ticket = start_import(session, "knowledge-r43")
    validated = parse_export(
        *encoded_export(document(43)),
        scope=SCOPE,
        manifest_id=ticket.manifest_id,
        now=ticket.started_at,
    )
    prepare_restore(migrated_engine)
    before = database_state(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        with pytest.raises(KnowledgeImportError, match="IMPORT_REPLACED"):
            finish_import(session, ticket, validated)
        assert not fail_import(session, ticket, "EXPORT_INVALID")
    assert database_state(migrated_engine) == before


def test_old_tokens_and_noop_stay_blocked_until_fresh_full(signed_in, migrated_engine, tmp_path):
    client = signed_in
    assert client.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    path = tmp_path / "before.token"
    issue_import_token(migrated_engine, ["knowledge"], path)
    for revision in (41, 42):
        publish(client, document(revision))
        assert (
            client.post(IMPORTS, json={"manifest_id": f"knowledge-r{revision}"}).status_code == 201
        )
    prepare_restore(migrated_engine)
    reset_password(migrated_engine, "restored-administrator-password")
    response = client.post(
        "/api/v1/auth/login", json={"password": "restored-administrator-password"}
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    for version, enabled in ((1, False), (2, True)):
        assert (
            client.patch(
                "/api/v1/knowledge/scopes/knowledge",
                json={"expected_configuration_version": version, "enabled": enabled},
            ).status_code
            == 200
        )
    with Session(migrated_engine) as session:
        result = claim_eligibility(
            session, scope_key="knowledge", claim_id=CLAIM, objective="RECALL"
        )
        assert not result["eligible"] and "SYNC_NOT_READY" in result["reasons"]
    client.cookies.clear()
    client.headers.pop("Origin")
    client.headers.pop("X-CSRF-Token")
    client.headers["Authorization"] = "Bearer " + path.read_text().strip()
    assert_error(client.post(IMPORTS, json={"manifest_id": "knowledge-r42"}), 401, "AUTH_REQUIRED")
    replacement = tmp_path / "after.token"
    issue_import_token(migrated_engine, ["knowledge"], replacement)
    client.headers["Authorization"] = "Bearer " + replacement.read_text().strip()
    for revision in (41, 42):
        response = client.post(IMPORTS, json={"manifest_id": f"knowledge-r{revision}"})
        assert response.status_code == 200 and response.json()["outcome"] == "NOOP"
        assert (
            response.json()["sync_state"] == "BLOCKED" and response.json()["requires_new_revision"]
        )
    publish(client, document(40))
    assert_error(client.post(IMPORTS, json={"manifest_id": "knowledge-r40"}), 409, "STALE_REVISION")
    manifest, _ = publish(client, document(43))
    manifest.write_bytes(manifest.read_bytes() + b" ")
    assert_error(client.post(IMPORTS, json={"manifest_id": "knowledge-r43"}), 422, "HASH_MISMATCH")
    with Session(migrated_engine) as session:
        assert session.get(KnowledgeScope, "knowledge").sync_state == "BLOCKED"
    publish(client, document(43))
    response = client.post(IMPORTS, json={"manifest_id": "knowledge-r43"})
    assert response.status_code == 201 and response.json()["sync_state"] == "READY"
    assert not response.json()["requires_new_revision"]
    with Session(migrated_engine) as session:
        result = claim_eligibility(
            session, scope_key="knowledge", claim_id=CLAIM, objective="RECALL"
        )
        assert result["eligible"]


@pytest.mark.parametrize("bearer", [False, True])
def test_file_phase_result_cannot_cross_restore_boundary(
    signed_in, migrated_engine, tmp_path, monkeypatch, bearer
):
    client = signed_in
    assert client.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    if bearer:
        path = tmp_path / "inflight.token"
        issue_import_token(migrated_engine, ["knowledge"], path)
        client.cookies.clear()
        client.headers.pop("Origin")
        client.headers["Authorization"] = "Bearer " + path.read_text().strip()
    publish(client, document())
    original = api.load_export

    def prepare_during_read(*args, **kwargs):
        validated = original(*args, **kwargs)
        assert client.app.state.database.engine.pool.checkedout() == 0
        prepare_restore(migrated_engine)
        return validated

    monkeypatch.setattr(api, "load_export", prepare_during_read)
    assert_error(
        client.post(IMPORTS, json={"manifest_id": "knowledge-r42"}),
        401 if bearer else 409,
        "AUTH_REQUIRED" if bearer else "IMPORT_REPLACED",
    )
    with Session(migrated_engine) as session:
        scope = session.get(KnowledgeScope, "knowledge")
        assert scope.sync_state == "BLOCKED" and scope.requires_new_revision
        assert scope.current_import_id is None and scope.lease_token is None


def test_preparation_waits_for_final_import_then_blocks_its_result(
    signed_in, migrated_engine, monkeypatch
):
    client = signed_in
    assert client.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    publish(client, document())
    original = api.finish_import
    entered, release = Event(), Event()

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(api, "finish_import", pause)
    with ThreadPoolExecutor(max_workers=2) as executor:
        importing = executor.submit(client.post, IMPORTS, json={"manifest_id": "knowledge-r42"})
        try:
            assert entered.wait(5)
            preparing = executor.submit(prepare_restore, migrated_engine)
            deadline = monotonic() + 3
            with migrated_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                while monotonic() < deadline:
                    if connection.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname=current_database() AND wait_event_type='Lock' "
                            "AND query LIKE '%admin_credentials%FOR UPDATE%'"
                        )
                    ):
                        break
                    sleep(0.02)
                else:
                    pytest.fail("Restore preparation did not wait for the administrator lock")
            assert not preparing.done()
        finally:
            release.set()
        response = importing.result(timeout=5)
        assert response.status_code == 201
        assert preparing.result(timeout=5)["blocked_scopes"] == 1
    with Session(migrated_engine) as session:
        scope = session.get(KnowledgeScope, "knowledge")
        assert scope.sync_state == "BLOCKED" and scope.requires_new_revision
        assert scope.current_import_id == UUID(response.json()["import_id"])


def test_real_tty_preparation_and_cancel(signed_in, migrated_engine):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)
    code, transcript = run_terminal(
        ["prepare-restore"], [("RESTORE를 입력하세요: ", "cancel")], command=COMMAND
    )
    assert code == 1 and "취소" in transcript
    assert database_state(migrated_engine) == before
    code, transcript = run_terminal(
        ["prepare-restore"], [("RESTORE를 입력하세요: ", "RESTORE")], command=COMMAND
    )
    assert code == 0 and "복원 준비 완료" in transcript and SECRET not in transcript
    assert_prepared_preserves_data(before, database_state(migrated_engine))


def test_real_cli_rejects_piped_confirmation_without_modifying_db(signed_in, migrated_engine):
    seed_restore_data(migrated_engine)
    before = database_state(migrated_engine)
    result = subprocess.run(
        COMMAND + ["prepare-restore"], input="RESTORE\n", capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 1 and "TTY" in result.stderr
    assert database_state(migrated_engine) == before


def test_missing_schema_fails_before_restore_confirmation(database_engine):
    code, transcript = run_terminal(["prepare-restore"], [], command=COMMAND)
    assert code == 1 and "alembic upgrade head" in transcript
    assert "RESTORE를 입력하세요" not in transcript
