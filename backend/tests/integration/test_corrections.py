import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

import pytest
from knowledge_helpers import SCOPE, document, encoded_export, publish
from test_knowledge_import_api import import_client as import_client
from test_knowledge_import_api import post
from test_knowledge_recovery import database_state
from test_review import CORRECTIONS, ISSUES, blocked, proposal, send

from personal_learning_app import review_sync
from personal_learning_app.corrections import export_requests, receive_result
from personal_learning_app.knowledge_imports import KnowledgeImportError

pytestmark = pytest.mark.integration


def corrected():
    full = document(43)
    source = full["source_snapshots"][0]
    source.update(
        source_snapshot_id="snapshot:fixed", source_content_hash="b" * 64, source_revision=2
    )
    claim = full["claims"][0]
    claim["study"]["source_snapshot_ids"] = ["snapshot:fixed"]
    claim["statement"] += " 새 표현입니다."
    projection = {k: claim[k] for k in ("concept_id", "statement", "qualifiers")}
    digest = sha256(
        json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    claim["claim_content_hash"] = claim["study"]["claim_content_hash"] = digest
    claim["verification"].update(record_id="verified:2", revision=2, claim_content_hash=digest)
    return full


def approve(c, i):
    value = proposal() | {"manifest_id": f"knowledge-review-{i}", "issue_id": f"issue:{i}"}
    value["patch"]["start_byte"] += i
    response = send(c, value)
    path = ISSUES + "/" + response.json()["id"]
    detail = c.get(path).json()
    result = c.post(
        path + "/decisions",
        json=dict(
            expected_version=1,
            action="APPROVE",
            revision=1,
            patch_hash=detail["patch_hash"],
            expected_note_hash=value["patch"]["expected_note_hash"],
        ),
    )
    return result.json()["decision"]["request_id"]


@pytest.fixture
def pending(import_client, migrated_engine):
    c = import_client
    full = blocked()
    full["claims"][0]["blocking_issue_refs"] = ["issue:1", "issue:2"]
    publish(c, full)
    assert post(c).status_code == 201
    ids = [approve(c, i) for i in (1, 2)]
    requests = export_requests(migrated_engine, "knowledge")["requests"]
    assert [r["request_id"] for r in requests] == ids
    return c, requests


def report(request, n=1, status="APPLIED", full=None):
    value = dict(
        schema_version=1,
        manifest_id=f"knowledge-result-{request['request_id']}-{n}",
        vault_id=SCOPE.vault_id,
        scope_id=SCOPE.scope_id,
        request_id=request["request_id"],
        sequence=n,
        patch_hash=request["patch_hash"],
        observed_note_hash=request["patch"]["expected_note_hash"],
        status=status,
    )
    if status == "APPLIED":
        full = full or corrected()
        value["applied"] = dict(
            full_id=full["manifest_id"],
            full_hash=sha256(encoded_export(full)[0]).hexdigest(),
            source_snapshot_id="snapshot:fixed",
            note_hash="b" * 64,
            claims={claim["claim_id"]: claim["claim_content_hash"] for claim in full["claims"]},
        )
    if status == "FAILED_CONFLICT":
        value["observed_note_hash"] = "b" * 64
    return value


def write_result(c, value):
    root = c.app.state.settings.knowledge_export_dir / SCOPE.relative_dir / "results"
    root.mkdir(parents=True, exist_ok=True)
    name = value["manifest_id"]
    raw, meta = encoded_export(value)
    (root / f"{name}.json").write_bytes(raw)
    (root / f"{name}.meta.json").write_bytes(meta)
    return name


def receive(c, value):
    return receive_result(
        c.app.state.database.engine,
        c.app.state.settings.knowledge_export_dir,
        write_result(c, value),
    )["status"]


@pytest.mark.parametrize("result_first", [True, False])
def test_result_and_full_must_both_match_and_do_not_approve_study(
    pending, migrated_engine, result_first
):
    c, (first, second) = pending
    value = report(first)
    conflict = report(second, status="FAILED_CONFLICT")
    if result_first:
        assert receive(c, value) == "SYNCING"
        assert receive(c, value) == "SYNCING"
    publish(c, corrected())
    assert post(c, "knowledge-r43").status_code == 201
    if not result_first:
        assert receive(c, value) == "COMPLETED"
    assert receive(c, conflict) == "FAILED_CONFLICT"
    assert c.get(CORRECTIONS + first["request_id"]).json()["request_status"] == "COMPLETED"
    after = database_state(migrated_engine)
    assert len(after["correction_results"]) == 2 and len(after["knowledge_blocks"]) == 2
    assert not after["learning_events"]
    assert {row["status"] for row in after["review_issues"]} == {"RESOLVED", "CONFLICT"}
    assert receive(c, value) == "COMPLETED"
    assert export_requests(migrated_engine, "knowledge")["requests"] == []
    assert database_state(migrated_engine) == after


@pytest.mark.parametrize(
    "bad", ["full_hash", "claims", "source", "block", "expired", "verification"]
)
def test_unconfirmed_application_never_completes(pending, bad):
    c, (first, _) = pending
    full = corrected()
    claim = full["claims"][0]
    if bad == "block":
        claim["blocking_issue_refs"] = ["issue:1"]
    if bad == "source":
        full["source_snapshots"][0]["source_id"] = "note:different"
    if bad == "expired":
        claim["verification"]["valid_until"] = "2026-11-29T00:00:00Z"
    if bad == "verification":
        claim["verification"]["status"] = "NEEDS_REVIEW"
    publish(c, full)
    assert post(c, "knowledge-r43").status_code == 201
    value = report(first, full=full)
    if bad == "claims":
        value["applied"]["claims"][claim["claim_id"]] = "a" * 64
    if bad == "full_hash":
        value["applied"]["full_hash"] = "0" * 64
    assert receive(c, value) == "SYNCING"
    with pytest.raises(KnowledgeImportError, match="REVIEW_CONFLICT"):
        receive(c, report(first, 2, "FAILED_RETRYABLE"))


def test_retry_reexports_same_request_and_conflicts_need_a_new_proposal(pending, migrated_engine):
    c, (first, second) = pending
    assert receive(c, report(first, 1, "APPLYING")) == "APPLYING"
    assert export_requests(migrated_engine, "knowledge")["requests"] == [second]
    assert receive(c, report(first, 3, "FAILED_RETRYABLE")) == "FAILED_RETRYABLE"
    assert export_requests(migrated_engine, "knowledge")["requests"] == [first, second]
    with pytest.raises(KnowledgeImportError, match="REVISION_CONFLICT"):
        receive(c, report(first, 2, "APPLYING"))
    with pytest.raises(KnowledgeImportError, match="MANIFEST_CONFLICT"):
        receive(c, report(first, 1, "FAILED_RETRYABLE"))
    assert receive(c, report(first, 4, "FAILED_CONFLICT")) == "FAILED_CONFLICT"
    with pytest.raises(KnowledgeImportError, match="REVIEW_CONFLICT"):
        receive(c, report(first, 5))
    new = proposal(2) | {"issue_id": "issue:1", "manifest_id": "knowledge-updated"}
    assert send(c, new).status_code == 201
    assert export_requests(migrated_engine, "knowledge")["requests"] == [second]


def test_cli_rejects_unapproved_and_mismatched_results_independently(pending, monkeypatch, capsys):
    c, (first, second) = pending
    monkeypatch.setattr(review_sync, "load_settings", lambda: c.app.state.settings)
    assert review_sync.main(["export", "knowledge"]) == 0
    assert json.loads(capsys.readouterr().out)["requests"] == [first, second]
    invalid = [
        report(first) | {"request_id": str(uuid4())},
        report(first, 2) | {"patch_hash": "0" * 64},
        report(first, 3) | {"observed_note_hash": "f" * 64},
    ]
    good = report(second, status="FAILED_CONFLICT")
    names = [write_result(c, v) for v in [*invalid, good]]
    assert review_sync.main(["receive", "../private", *names]) == 1
    output = capsys.readouterr().out
    assert "private" not in output and "patch" not in output
    rows = [json.loads(line) for line in output.splitlines()]
    assert [r["error"] for r in rows[:-1]] == [
        "INVALID_INPUT",
        "REVIEW_NOT_FOUND",
        "REVIEW_CONFLICT",
        "REVIEW_CONFLICT",
    ]
    assert rows[-1]["status"] == "FAILED_CONFLICT"


@pytest.mark.fresh_database
def test_concurrent_receipts_and_downgrade(pending, migrated_engine, migration_command):
    c, (first, _) = pending
    name = write_result(c, report(first))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: receive_result(
                    migrated_engine, c.app.state.settings.knowledge_export_dir, name
                ),
                range(2),
            )
        )
    assert results[0] == results[1]
    assert len(database_state(migrated_engine)["correction_results"]) == 1
    result = subprocess.run(
        migration_command[:-2] + ["downgrade", "0022_review_requests"], capture_output=True
    )
    assert result.returncode and b"Cannot discard correction results" in result.stderr


def test_stale_scope_blocks_reexport_without_losing_late_results(pending, migrated_engine):
    c, (first, second) = pending
    publish(c, corrected())
    assert post(c, "knowledge-r43").status_code == 201
    data = export_requests(migrated_engine, "knowledge")
    assert data["requests"] == []
    assert data["blocked_request_ids"] == [first["request_id"], second["request_id"]]
    unrelated = report(first)
    unrelated["applied"]["full_id"] = "other-r43"
    with pytest.raises(KnowledgeImportError, match="EXPORT_INVALID"):
        receive(c, unrelated)
    assert receive(c, report(first)) == "COMPLETED"
    assert receive(c, report(second, status="FAILED_CONFLICT")) == "FAILED_CONFLICT"


CANDIDATES = "/api/v1/knowledge/scopes/knowledge/candidates"
RECEIVE = "/api/v1/knowledge/correction-results"


def test_candidates_and_admin_result_reuse_cli_contract(pending):
    client, requests = pending
    result = report(requests[0], status="APPLYING")
    name = write_result(client, result)
    before = client.get(CORRECTIONS + result["request_id"]).json()
    candidates = client.get(CANDIDATES).json()["candidates"]
    assert candidates["imports"] == {"manifest_id": "knowledge-r42"}
    assert candidates["review-imports"]["manifest_id"].startswith("knowledge-")
    assert candidates["correction-results"] == {"manifest_id": name}
    assert client.get(CORRECTIONS + result["request_id"]).json() == before
    body = {"manifest_id": name}
    assert (
        client.post(RECEIVE, json=body, headers={"Origin": "https://invalid.test"}).status_code
        == 403
    )
    assert client.post(RECEIVE, json=body, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post(RECEIVE, json=body | {"path": "x"}).status_code == 422
    assert client.get(CORRECTIONS + result["request_id"]).json() == before
    assert client.post(RECEIVE, json=body).json() == {
        "request_id": result["request_id"],
        "status": "APPLYING",
    }
    assert receive(client, result) == "APPLYING"


def test_candidate_read_only_and_recheck(import_client):
    c = import_client
    path, meta = publish(c, document())
    (path.parent / "knowledge-r43.json").write_bytes(b"incomplete")
    (path.parent / "knowledge-r44.meta.json").symlink_to(meta)
    (path.parent / "results").symlink_to(path.parent)
    data = c.get(CANDIDATES).json()["candidates"]
    assert data == {
        "imports": {"manifest_id": "knowledge-r42"},
        "review-imports": None,
        "correction-results": {"error": "EXPORT_INVALID"},
    }
    path.write_bytes(b"{}")
    assert c.get(CANDIDATES).json()["candidates"]["imports"] == {"error": "HASH_MISMATCH"}
    assert c.get("/api/v1/knowledge/scopes").json()["scopes"][0]["head"] is None
    assert post(c).json()["error"]["code"] == "HASH_MISMATCH"


def test_sync_requires_session(knowledge_client):
    c = knowledge_client
    assert c.get(CANDIDATES).status_code == 401
    assert c.post(RECEIVE, json={"manifest_id": "knowledge-r42"}).status_code == 401
    c.headers["Authorization"] = "Bearer test-only"
    assert c.get(CANDIDATES).status_code == 403
    assert c.post(RECEIVE, json={"manifest_id": "knowledge-r42"}).status_code == 403
