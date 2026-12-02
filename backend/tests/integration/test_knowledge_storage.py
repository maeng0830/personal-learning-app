import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Barrier

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from knowledge_helpers import encoded_export, example_document
from sqlalchemy import func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from personal_learning_app import knowledge_imports
from personal_learning_app.auth import AdminCredential, initialize_admin
from personal_learning_app.knowledge import ExportScope, ExportValidationError, parse_export
from personal_learning_app.knowledge_files import load_export
from personal_learning_app.knowledge_imports import (
    KnowledgeImportError,
    fail_import,
    finish_import,
    register_scope,
    start_import,
    update_scope,
)
from personal_learning_app.knowledge_models import (
    KnowledgeBlock,
    KnowledgeClaim,
    KnowledgeClaimSource,
    KnowledgeClaimVersion,
    KnowledgeConcept,
    KnowledgeImport,
    KnowledgeScope,
    KnowledgeSourceSnapshot,
    KnowledgeVerification,
)
from personal_learning_app.learning_models import Base

pytestmark = pytest.mark.integration
DEFAULT_SCOPE = ExportScope(
    scope_key="knowledge",
    vault_id="vault:demo",
    scope_id="scope:demo:states",
    relative_dir="spring-tx",
)


def register(engine, mapping=DEFAULT_SCOPE):
    with Session(engine) as session, session.begin():
        register_scope(session, mapping)


def document_for(mapping=DEFAULT_SCOPE, revision=42, *, empty=False):
    document = example_document("knowledge-r43" if empty else "knowledge-r42")
    document.update(
        manifest_id=f"{mapping.scope_key}-r{revision}",
        vault_id=mapping.vault_id,
        scope_id=mapping.scope_id,
        export_revision=revision,
    )
    return document


def begin(engine, manifest_id):
    with Session(engine) as session, session.begin():
        return start_import(session, manifest_id)


def parsed(ticket, document):
    return parse_export(
        *encoded_export(document),
        scope=ticket.scope,
        manifest_id=ticket.manifest_id,
        now=ticket.started_at,
    )


def apply(engine, document):
    ticket = begin(engine, document["manifest_id"])
    result = parsed(ticket, document)
    try:
        with Session(engine) as session, session.begin():
            return finish_import(session, ticket, result)
    except KnowledgeImportError as error:
        with Session(engine) as session, session.begin():
            fail_import(session, ticket, error.code)
        raise


def state(engine, key="knowledge"):
    with Session(engine) as session:
        row = session.get(KnowledgeScope, key)
        return row.sync_state, row.requires_new_revision, row.current_import_id, row.lease_token


def count(engine, model):
    with Session(engine) as session:
        return session.scalar(select(func.count()).select_from(model))


def test_migration_matches_metadata_and_keeps_existing_auth(database_engine, migration_command):
    subprocess.run(migration_command[:-1] + ["0003_login_limits"], check=True, capture_output=True)
    initialize_admin(database_engine, "test-only-existing-password")
    with Session(database_engine) as session:
        original = session.get(AdminCredential, 1).password_hash
    subprocess.run(migration_command, check=True, capture_output=True)
    subprocess.run(migration_command, check=True, capture_output=True)
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    with Session(database_engine) as session:
        assert session.get(AdminCredential, 1).password_hash == original
    assert count(database_engine, KnowledgeScope) == 0


def test_scope_registration_configuration_and_duplicates(migrated_engine):
    register(migrated_engine)
    assert state(migrated_engine) == ("EMPTY", False, None, None)
    with pytest.raises(KnowledgeImportError, match="CONFIGURATION_CONFLICT"):
        register(migrated_engine)
    alias = DEFAULT_SCOPE.model_copy(update={"scope_key": "alias"})
    with pytest.raises(KnowledgeImportError, match="CONFIGURATION_CONFLICT"):
        register(migrated_engine, alias)
    with Session(migrated_engine) as session, session.begin():
        with pytest.raises(KnowledgeImportError, match="CONFIGURATION_CONFLICT"):
            update_scope(
                session, "knowledge", expected_configuration_version=1, relative_dir="other"
            )
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    with Session(migrated_engine) as session, session.begin():
        row = update_scope(
            session, "knowledge", expected_configuration_version=2, relative_dir="other"
        )
        assert row.sync_state == "BLOCKED" and row.configuration_version == 3
        update_scope(session, "knowledge", expected_configuration_version=3, enabled=True)
        assert row.sync_state == "BLOCKED"
    with Session(migrated_engine) as session, session.begin():
        with pytest.raises(KnowledgeImportError, match="CONFIGURATION_CONFLICT"):
            update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)


def test_storage_requires_caller_owned_transaction(migrated_engine):
    with Session(migrated_engine) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            register_scope(session, DEFAULT_SCOPE)
    register(migrated_engine)
    with Session(migrated_engine) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            start_import(session, "knowledge-r42")


def test_file_validation_runs_without_db_checkout_and_failure_stays_durable(
    migrated_engine, tmp_path
):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    ticket = begin(migrated_engine, "knowledge-r43")
    folder = tmp_path / DEFAULT_SCOPE.relative_dir
    folder.mkdir()
    raw, meta = encoded_export(document_for(revision=43))
    (folder / "knowledge-r43.json").write_bytes(raw + b" ")
    (folder / "knowledge-r43.meta.json").write_bytes(meta)
    assert migrated_engine.pool.checkedout() == 0
    with pytest.raises(ExportValidationError, match="HASH_MISMATCH") as error:
        load_export(
            tmp_path, scope=ticket.scope, manifest_id=ticket.manifest_id, now=ticket.started_at
        )
    assert migrated_engine.pool.checkedout() == 0
    with Session(migrated_engine) as session, session.begin():
        fail_import(session, ticket, error.value.code)
    assert state(migrated_engine)[:3] == ("BLOCKED", True, first.import_id)


def test_full_snapshot_noop_and_immutable_proofs(migrated_engine):
    register(migrated_engine)
    result = apply(migrated_engine, document_for())
    repeat = apply(migrated_engine, document_for())
    assert result.outcome == "APPLIED" and repeat.outcome == "NOOP"
    assert result.import_id == repeat.import_id == repeat.head_import_id
    assert result.changes["claims"] == {"added": 1, "changed": 0, "deactivated": 0}
    assert count(migrated_engine, KnowledgeImport) == 1
    assert count(migrated_engine, KnowledgeClaimVersion) == 1
    assert count(migrated_engine, KnowledgeVerification) == 1
    assert count(migrated_engine, KnowledgeClaimSource) == 1
    assert count(migrated_engine, KnowledgeConcept) == 1
    assert count(migrated_engine, KnowledgeSourceSnapshot) == 1
    with Session(migrated_engine) as session:
        stored = session.get(KnowledgeImport, result.import_id)
        assert (
            stored.manifest_sha256
            == json.loads(encoded_export(document_for())[1])["manifest_sha256"]
        )
        assert stored.adapter_version == "direct-v1"
        assert session.get(KnowledgeClaim, (DEFAULT_SCOPE.vault_id, "claim:demo:ready-only")).active


def test_empty_full_releases_ownership_and_old_noop_does_not_rollback(migrated_engine):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    empty = apply(migrated_engine, document_for(revision=43, empty=True))
    old = apply(migrated_engine, document_for())
    assert empty.changes["claims"]["deactivated"] == 1
    assert old.import_id == first.import_id and old.head_import_id == empty.import_id
    assert state(migrated_engine)[:3] == ("READY", False, empty.import_id)
    with Session(migrated_engine) as session:
        claim = session.get(KnowledgeClaim, (DEFAULT_SCOPE.vault_id, "claim:demo:ready-only"))
        assert claim.owner_scope_key is None and not claim.active
        assert claim.current_import_id == first.import_id
    assert count(migrated_engine, KnowledgeClaimVersion) == 1


@pytest.mark.parametrize(
    "kind,code",
    [
        ("same_id", "MANIFEST_CONFLICT"),
        ("same_revision", "REVISION_CONFLICT"),
        ("stale", "STALE_REVISION"),
    ],
)
def test_revision_conflicts_preserve_head(migrated_engine, kind, code):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    document = document_for(revision=41 if kind == "stale" else 42)
    if kind == "same_id":
        document["concepts"][0]["importance"] = 4
    elif kind == "same_revision":
        document["manifest_id"] = "knowledge-copy42"
    with pytest.raises(KnowledgeImportError, match=code):
        apply(migrated_engine, document)
    assert count(migrated_engine, KnowledgeImport) == 1
    assert state(migrated_engine)[2] == first.import_id
    assert state(migrated_engine)[0] == ("READY" if kind == "stale" else "BLOCKED")


@pytest.mark.parametrize("kind", ["verification", "source", "old_revision", "record_id"])
def test_immutable_source_and_verification_conflicts_roll_back(migrated_engine, kind):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    second = document_for(revision=43)
    verification = second["claims"][0]["verification"]
    if kind == "source":
        second["source_snapshots"][0]["source_content_hash"] = "0" * 64
    elif kind == "verification":
        verification["status"] = "CONTRADICTED"
    elif kind == "record_id":
        verification["revision"] = 2
    else:
        second["claims"][0]["verification"].update(
            revision=0,
            record_id=None,
            status="UNVERIFIED",
            checked_at=None,
            valid_until=None,
            evidence=[],
        )
    with pytest.raises(KnowledgeImportError):
        apply(migrated_engine, second)
    assert count(migrated_engine, KnowledgeImport) == 1
    assert count(migrated_engine, KnowledgeVerification) == 1
    assert state(migrated_engine)[:3] == ("BLOCKED", True, first.import_id)


def test_changed_content_requires_new_verification_revision(migrated_engine):
    register(migrated_engine)
    apply(migrated_engine, document_for())
    second = document_for(revision=43)
    claim = second["claims"][0]
    claim["statement"] += " 새 내용입니다."
    projection = {key: claim[key] for key in ("concept_id", "statement", "qualifiers")}
    digest = sha256(
        json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    claim["claim_content_hash"] = claim["study"]["claim_content_hash"] = digest
    claim["verification"]["claim_content_hash"] = digest
    with pytest.raises(KnowledgeImportError, match="VERIFICATION_CONFLICT"):
        apply(migrated_engine, second)
    claim["verification"].update(revision=2, record_id="verification:demo:ready-only:2")
    applied = apply(migrated_engine, second)
    assert applied.changes["claims"]["changed"] == 1
    assert count(migrated_engine, KnowledgeVerification) == 2
    assert count(migrated_engine, KnowledgeClaimVersion) == 2


def test_block_omission_never_resolves_observed_issue(migrated_engine):
    register(migrated_engine)
    first = document_for()
    first["claims"][0]["blocking_issue_refs"] = ["issue:demo:block"]
    applied = apply(migrated_engine, first)
    apply(migrated_engine, document_for(revision=43))
    with Session(migrated_engine) as session:
        block = session.get(
            KnowledgeBlock, (DEFAULT_SCOPE.vault_id, "claim:demo:ready-only", "issue:demo:block")
        )
        assert block.first_seen_import_id == applied.import_id


def test_set_valued_list_order_does_not_change_verification_or_change_counts(migrated_engine):
    register(migrated_engine)
    first = document_for()
    first["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    source = dict(first["source_snapshots"][0])
    source.update(source_snapshot_id="snapshot:demo:second", source_id="note:demo:second")
    first["source_snapshots"].append(source)
    claim = first["claims"][0]
    claim["study"]["source_snapshot_ids"].append(source["source_snapshot_id"])
    claim["blocking_issue_refs"] = ["issue:demo:a", "issue:demo:b"]
    evidence = dict(claim["verification"]["evidence"][0])
    evidence["evidence_id"] = "evidence:demo:second"
    claim["verification"]["evidence"].append(evidence)
    apply(migrated_engine, first)
    second = json.loads(json.dumps(first))
    second.update(manifest_id="knowledge-r43", export_revision=43)
    second["concepts"][0]["learning_objectives"].reverse()
    second["source_snapshots"].reverse()
    claim = second["claims"][0]
    claim["study"]["source_snapshot_ids"].reverse()
    claim["blocking_issue_refs"].reverse()
    claim["verification"]["evidence"].reverse()
    result = apply(migrated_engine, second)
    assert result.changes["concepts"]["changed"] == result.changes["claims"]["changed"] == 0
    assert count(migrated_engine, KnowledgeVerification) == 1


def test_scope_transfer_requires_release_and_preserves_identity(migrated_engine):
    other = DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "scope_id": "scope:demo:other"})
    register(migrated_engine)
    register(migrated_engine, other)
    first = apply(migrated_engine, document_for())
    with pytest.raises(KnowledgeImportError, match="SCOPE_OWNERSHIP_CONFLICT"):
        apply(migrated_engine, document_for(other))
    apply(migrated_engine, document_for(revision=43, empty=True))
    second = apply(migrated_engine, document_for(other))
    with Session(migrated_engine) as session:
        claim = session.get(KnowledgeClaim, (DEFAULT_SCOPE.vault_id, "claim:demo:ready-only"))
        assert claim.owner_scope_key == "other" and claim.current_import_id == second.import_id
        assert session.get(
            KnowledgeClaimVersion, (first.import_id, DEFAULT_SCOPE.vault_id, claim.claim_id)
        )
    apply(migrated_engine, document_for(revision=44, empty=True))
    assert count(migrated_engine, KnowledgeClaim) == 1


def test_distinct_vaults_allow_same_external_ids_and_reject_cross_vault_head(migrated_engine):
    other = DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "vault_id": "vault:other"})
    register(migrated_engine)
    register(migrated_engine, other)
    apply(migrated_engine, document_for())
    second = apply(migrated_engine, document_for(other))
    assert count(migrated_engine, KnowledgeClaim) == 2
    with pytest.raises(IntegrityError):
        with Session(migrated_engine) as session, session.begin():
            session.get(KnowledgeScope, "knowledge").current_import_id = second.import_id
            session.flush()


def test_new_failure_cannot_be_cleared_by_old_noop(migrated_engine):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    ticket = begin(migrated_engine, "knowledge-r43")
    with Session(migrated_engine) as session, session.begin():
        assert fail_import(session, ticket, "HASH_MISMATCH")
    noop = apply(migrated_engine, document_for())
    assert noop.sync_state == "BLOCKED" and state(migrated_engine)[1]
    new = apply(migrated_engine, document_for(revision=43))
    assert new.import_id != first.import_id and state(migrated_engine)[:2] == ("READY", False)


def test_current_head_failure_can_recover_with_same_head(migrated_engine):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    ticket = begin(migrated_engine, "knowledge-r42")
    with Session(migrated_engine) as session, session.begin():
        fail_import(session, ticket, "MANIFEST_NOT_FOUND")
    assert state(migrated_engine)[:2] == ("BLOCKED", False)
    noop = apply(migrated_engine, document_for())
    assert noop.outcome == "NOOP" and noop.import_id == first.import_id
    assert state(migrated_engine)[:2] == ("READY", False)


@pytest.mark.parametrize("blocked", [False, True])
def test_historical_file_error_and_stale_request_preserve_prior_health(migrated_engine, blocked):
    register(migrated_engine)
    apply(migrated_engine, document_for())
    current = apply(migrated_engine, document_for(revision=43))
    if blocked:
        failed = begin(migrated_engine, "knowledge-r44")
        with Session(migrated_engine) as session, session.begin():
            fail_import(session, failed, "HASH_MISMATCH")
    historical = begin(migrated_engine, "knowledge-r42")
    with Session(migrated_engine) as session, session.begin():
        fail_import(session, historical, "MANIFEST_NOT_FOUND")
    expected = ("BLOCKED", True) if blocked else ("READY", False)
    assert state(migrated_engine)[:3] == (*expected, current.import_id)
    with pytest.raises(KnowledgeImportError, match="STALE_REVISION"):
        apply(migrated_engine, document_for(revision=41))
    assert state(migrated_engine)[:3] == (*expected, current.import_id)


def test_disabled_scope_and_inactive_claim_do_not_release_ownership(migrated_engine):
    other = DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "scope_id": "scope:demo:other"})
    register(migrated_engine)
    register(migrated_engine, other)
    first = document_for()
    first["claims"][0]["active"] = False
    apply(migrated_engine, first)
    with Session(migrated_engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    with pytest.raises(KnowledgeImportError, match="SCOPE_OWNERSHIP_CONFLICT"):
        apply(migrated_engine, document_for(other))


def test_claim_source_fk_rejects_known_source_outside_current_snapshot(migrated_engine):
    register(migrated_engine)
    apply(migrated_engine, document_for())
    document = document_for(revision=43)
    document["source_snapshots"][0]["source_snapshot_id"] = "snapshot:demo:second"
    document["claims"][0]["study"]["source_snapshot_ids"] = ["snapshot:demo:second"]
    current = apply(migrated_engine, document)
    with pytest.raises(IntegrityError):
        with Session(migrated_engine) as session, session.begin():
            session.execute(
                insert(KnowledgeClaimSource).values(
                    import_id=current.import_id,
                    vault_id=DEFAULT_SCOPE.vault_id,
                    claim_id="claim:demo:ready-only",
                    source_snapshot_id="snapshot:demo:states:1",
                )
            )


def test_expired_ticket_is_fenced_by_replacement(migrated_engine):
    register(migrated_engine)
    old = begin(migrated_engine, "knowledge-r42")
    old_data = parsed(old, document_for())
    with Session(migrated_engine) as session, session.begin():
        session.get(KnowledgeScope, "knowledge").lease_expires_at = old.started_at - timedelta(
            seconds=1
        )
    replacement = begin(migrated_engine, "knowledge-r43")
    with pytest.raises(KnowledgeImportError, match="IMPORT_REPLACED"):
        with Session(migrated_engine) as session, session.begin():
            finish_import(session, old, old_data)
    with Session(migrated_engine) as session, session.begin():
        assert fail_import(session, old, "HASH_MISMATCH") is False
        assert session.get(KnowledgeScope, "knowledge").lease_token == replacement.token
    with Session(migrated_engine) as session, session.begin():
        finish_import(session, replacement, parsed(replacement, document_for(revision=43)))
    assert state(migrated_engine)[0] == "READY"


def test_configuration_change_cancels_old_ticket(migrated_engine):
    register(migrated_engine)
    ticket = begin(migrated_engine, "knowledge-r42")
    data = parsed(ticket, document_for())
    with Session(migrated_engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    with pytest.raises(KnowledgeImportError, match="IMPORT_REPLACED"):
        with Session(migrated_engine) as session, session.begin():
            finish_import(session, ticket, data)
    with Session(migrated_engine) as session, session.begin():
        assert fail_import(session, ticket, "HASH_MISMATCH") is False
    assert state(migrated_engine)[0] == "BLOCKED" and count(migrated_engine, KnowledgeImport) == 0


def test_cached_scope_is_refreshed_under_lock(migrated_engine):
    register(migrated_engine)
    with Session(migrated_engine) as cached, cached.begin():
        old = cached.get(KnowledgeScope, "knowledge")
        assert old.enabled
        with Session(migrated_engine) as other, other.begin():
            update_scope(other, "knowledge", expected_configuration_version=1, enabled=False)
        with pytest.raises(KnowledgeImportError, match="SCOPE_DISABLED"):
            start_import(cached, "knowledge-r42")
        assert not old.enabled


def test_lease_expiring_during_writes_rolls_back_new_history(migrated_engine, monkeypatch):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    ticket = begin(migrated_engine, "knowledge-r43")
    data = parsed(ticket, document_for(revision=43))
    times = iter([ticket.started_at, ticket.expires_at + timedelta(seconds=1)])
    monkeypatch.setattr(knowledge_imports, "_clock", lambda session: next(times))
    with pytest.raises(KnowledgeImportError, match="IMPORT_REPLACED"):
        with Session(migrated_engine) as session, session.begin():
            finish_import(session, ticket, data)
    assert count(migrated_engine, KnowledgeImport) == 1
    assert count(migrated_engine, KnowledgeClaimVersion) == 1
    assert state(migrated_engine)[2] == first.import_id


def test_same_scope_concurrent_start_has_one_owner(migrated_engine):
    register(migrated_engine)
    barrier = Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        try:
            return begin(migrated_engine, "knowledge-r42")
        except KnowledgeImportError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: attempt(), range(2)))
    assert sum(result == "IMPORT_IN_PROGRESS" for result in results) == 1


def test_cross_scope_concurrent_claim_ownership_is_serialized(migrated_engine):
    other = DEFAULT_SCOPE.model_copy(update={"scope_key": "other", "scope_id": "scope:demo:other"})
    register(migrated_engine)
    register(migrated_engine, other)
    barrier = Barrier(2)

    def attempt(mapping):
        ticket = begin(migrated_engine, f"{mapping.scope_key}-r42")
        data = parsed(ticket, document_for(mapping))
        barrier.wait(timeout=5)
        try:
            with Session(migrated_engine) as session, session.begin():
                return finish_import(session, ticket, data).outcome
        except KnowledgeImportError as error:
            with Session(migrated_engine) as session, session.begin():
                fail_import(session, ticket, error.code)
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, [DEFAULT_SCOPE, other]))
    assert sorted(results) == ["APPLIED", "SCOPE_OWNERSHIP_CONFLICT"]
    assert count(migrated_engine, KnowledgeImport) == count(migrated_engine, KnowledgeClaim) == 1


def test_database_failure_rolls_back_savepoint_even_if_caller_catches_it(
    migrated_engine, monkeypatch
):
    register(migrated_engine)
    first = apply(migrated_engine, document_for())
    original = knowledge_imports._save_history

    def fail_after_history(session, ticket, validated, import_id, *args):
        original(session, ticket, validated, import_id, *args)
        session.execute(
            insert(KnowledgeClaimSource).values(
                import_id=import_id,
                vault_id=ticket.scope.vault_id,
                claim_id="claim:demo:ready-only",
                source_snapshot_id="snapshot:missing",
            )
        )

    monkeypatch.setattr(knowledge_imports, "_save_history", fail_after_history)
    ticket = begin(migrated_engine, "knowledge-r43")
    data = parsed(ticket, document_for(revision=43))
    with Session(migrated_engine) as session, session.begin():
        with pytest.raises(IntegrityError):
            finish_import(session, ticket, data)
        assert session.scalar(select(func.count()).select_from(KnowledgeImport)) == 1
        assert session.get(KnowledgeScope, "knowledge").current_import_id == first.import_id
    with Session(migrated_engine) as session, session.begin():
        fail_import(session, ticket, "IMPORT_UNAVAILABLE")
    assert count(migrated_engine, KnowledgeClaimVersion) == 1
    assert state(migrated_engine)[0] == "BLOCKED"


@pytest.mark.parametrize(
    "table",
    [
        "knowledge_imports",
        "knowledge_concept_versions",
        "knowledge_claim_versions",
        "knowledge_source_snapshots",
        "knowledge_import_sources",
        "knowledge_verifications",
        "knowledge_claim_sources",
    ],
)
@pytest.mark.parametrize("operation", ["UPDATE", "DELETE"])
def test_history_cannot_be_changed_or_deleted(migrated_engine, table, operation):
    register(migrated_engine)
    apply(migrated_engine, document_for())
    command = (
        f"UPDATE {table} SET vault_id=vault_id" if operation == "UPDATE" else f"DELETE FROM {table}"
    )
    with pytest.raises(IntegrityError):
        with migrated_engine.begin() as connection:
            connection.execute(text(command))
    assert count(migrated_engine, KnowledgeClaimVersion) == 1
