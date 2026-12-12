from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from knowledge_helpers import SCOPE, assert_error, document, encoded_export, publish
from test_knowledge_import_api import import_client as import_client
from test_knowledge_import_api import post
from test_knowledge_recovery import database_state

from personal_learning_app.api import review
from personal_learning_app.review import NotePatch

pytestmark = pytest.mark.integration
PATH = "/api/v1/knowledge"
IMPORT = PATH + "/review-imports"
ISSUES = PATH + "/issues"
CORRECTIONS = PATH + "/corrections/"


def blocked(revision=42):
    full = document(revision)
    full["claims"][0]["blocking_issue_refs"] = ["issue:ttl"]
    return full


def proposal(revision=1):
    full = blocked()
    claim = full["claims"][0]
    source = full["source_snapshots"][0]
    return dict(
        schema_version=1,
        manifest_id=f"knowledge-review-{revision}",
        vault_id=SCOPE.vault_id,
        scope_id=SCOPE.scope_id,
        issue_id="issue:ttl",
        revision=revision,
        claims={claim["claim_id"]: claim["claim_content_hash"]},
        evidence=claim["verification"]["evidence"],
        version_scope="demo-v1",
        explanation="가상 규칙의 상태 표현 정정",
        patch=dict(
            source_snapshot_id=source["source_snapshot_id"],
            expected_note_hash=source["source_content_hash"],
            start_byte=12,
            before="대기",
            after="준비",
        ),
    )


def send(client, value):
    root = client.app.state.settings.knowledge_export_dir / SCOPE.relative_dir / "reviews"
    root.mkdir(parents=True, exist_ok=True)
    name = value["manifest_id"]
    raw, metadata = encoded_export(value)
    (root / f"{name}.json").write_bytes(raw)
    (root / f"{name}.meta.json").write_bytes(metadata)
    return client.post(IMPORT, json={"manifest_id": name})


@pytest.fixture
def active(import_client):
    publish(import_client, blocked())
    assert post(import_client).status_code == 201
    return import_client


def opened(client):
    result = send(client, proposal())
    assert result.status_code == 201, result.text
    path = ISSUES + "/" + result.json()["id"]
    detail = client.get(path).json()
    return path, dict(
        action="APPROVE",
        expected_version=detail["version"],
        revision=detail["revision"],
        patch_hash=detail["patch_hash"],
        expected_note_hash=detail["proposal"]["patch"]["expected_note_hash"],
    )


def test_approval_records_only_a_single_pending_request(active, migrated_engine):
    c = active
    before = database_state(migrated_engine)
    path, body = opened(c)
    assert body["patch_hash"] == NotePatch.model_validate(proposal()["patch"]).digest()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: c.post(path + "/decisions", json=body), range(2)))
    assert sorted(r.status_code for r in results) == [200, 409]
    data = next(r.json() for r in results if r.status_code == 200)
    assert data["status"] == "APPROVED"
    request_id = data["decision"]["request_id"]
    after = database_state(migrated_engine)
    assert send(c, proposal()).status_code == 200
    assert_error(send(c, proposal(2)), 409, "REVIEW_CONFLICT")
    assert_error(
        c.post(path + "/decisions", json=body | {"expected_version": 2}), 409, "REVIEW_CONFLICT"
    )
    request = c.get(CORRECTIONS + request_id).json()
    assert request["request_status"] == "PENDING_EXECUTION"
    assert request["patch"] == proposal()["patch"] and request["patch_hash"] == body["patch_hash"]
    assert c.get(ISSUES + "?status=OPEN").json()["issues"] == []
    assert c.get(ISSUES).json()["issues"][0]["status"] == "APPROVED"
    assert c.get(path).json()["decisions"] == [data["decision"]]
    assert database_state(migrated_engine) == after
    assert len(after["review_decisions"]) == len(after["review_proposals"]) == 1
    assert all(after[k] == v for k, v in before.items() if not k.startswith("review_"))


def test_defer_dispute_and_replacement_keep_history(active, migrated_engine):
    c = active
    path, approval = opened(c)

    def decide(**body):
        return c.post(path + "/decisions", json=body)

    assert decide(action="DEFER", expected_version=1).json()["status"] == "DEFERRED"
    assert_error(decide(**approval), 409, "REVIEW_CONFLICT")
    assert_error(decide(action="DISPUTE", expected_version=2), 422, "INVALID_INPUT")
    dispute = decide(action="DISPUTE", expected_version=2, reason="버전 확인")
    assert dispute.json()["status"] == "DISPUTED"
    assert_error(decide(**(approval | {"expected_version": 3})), 409, "REVIEW_CONFLICT")
    new = proposal(2)
    new["patch"]["after"] = "새 표현"
    assert send(c, new).status_code == 201
    assert_error(decide(**(approval | {"expected_version": 4})), 409, "REVIEW_CONFLICT")
    assert_error(send(c, proposal(2)), 409, "MANIFEST_CONFLICT")
    assert_error(send(c, proposal() | {"manifest_id": "knowledge-older"}), 409, "REVISION_CONFLICT")
    view = c.get(path).json()
    assert view["status"] == "OPEN" and view["version"] == 4
    assert view["decisions"][-1]["reason"] == "버전 확인"
    db = database_state(migrated_engine)
    assert len(db["review_proposals"]) == 2
    assert not any(row["request_id"] for row in db["review_decisions"])


@pytest.mark.parametrize("field", ["revision", "expected_note_hash", "patch_hash"])
def test_exact_approval(active, field):
    path, approval = opened(active)
    approval[field] = 2 if field == "revision" else "0" * 64
    assert_error(active.post(path + "/decisions", json=approval), 409, "REVIEW_CONFLICT")


def test_requires_current_full_and_rechecks_before_approval(import_client, migrated_engine):
    c = import_client
    assert_error(send(c, proposal()), 409, "REVIEW_SOURCE_CHANGED")
    publish(c, blocked())
    assert post(c).status_code == 201
    path, approval = opened(c)
    publish(c, document(43))
    assert post(c, "knowledge-r43").status_code == 201
    before = database_state(migrated_engine)
    assert_error(send(c, proposal()), 409, "REVIEW_SOURCE_CHANGED")
    assert_error(send(c, proposal(2)), 409, "REVIEW_SOURCE_CHANGED")
    assert_error(c.post(path + "/decisions", json=approval), 409, "REVIEW_SOURCE_CHANGED")
    assert database_state(migrated_engine) == before and before["knowledge_blocks"]


def test_invalid_review_file_does_not_change_scope(active, migrated_engine):
    initial = database_state(migrated_engine)
    value = proposal()
    for patch, code in [
        ({"after": "대기"}, 422),
        ({"source_snapshot_id": "missing"}, 409),
        ({"expected_note_hash": "a" * 64}, 409),
        ({"start_byte": -1}, 422),
        ({"path": "note.md"}, 422),
    ]:
        assert send(active, value | {"patch": value["patch"] | patch}).status_code == code
    assert_error(
        send(active, value | {"claims": {"claim:demo:ready-only": "0" * 64}}),
        409,
        "REVIEW_SOURCE_CHANGED",
    )
    assert_error(send(active, value | {"approved": True}), 422, "EXPORT_INVALID")
    assert_error(send(active, value | {"vault_id": "other"}), 422, "EXPORT_INVALID")
    assert database_state(migrated_engine) == initial


def test_configuration_changes_during_read(active, monkeypatch):
    original = review.read_review

    def change(*args):
        result = original(*args)
        for version, enabled in [(1, False), (2, True)]:
            response = active.patch(
                PATH + "/scopes/knowledge",
                json={"expected_configuration_version": version, "enabled": enabled},
            )
            assert response.status_code == 200
        return result

    monkeypatch.setattr(review, "read_review", change)
    response = send(active, proposal())
    assert_error(response, 409, "CONFIGURATION_CONFLICT")
    assert active.get(ISSUES).json() == {"issues": []}


def test_admin_only_and_id_only(active):
    c = active
    path, approval = opened(c)
    assert_error(c.post(IMPORT, json={"manifest_id": "../private"}), 422, "INVALID_INPUT")
    assert_error(
        c.post(IMPORT, json={"manifest_id": "knowledge-review-1", "patch": {}}),
        422,
        "INVALID_INPUT",
    )
    assert (
        c.post(
            IMPORT,
            json={"manifest_id": "knowledge-review-1"},
            headers={"Origin": "https://invalid.test"},
        ).status_code
        == 403
    )
    c.headers.pop("X-CSRF-Token")
    assert c.post(path + "/decisions", json=approval).status_code == 403
    assert c.post(IMPORT, json={"manifest_id": "knowledge-review-1"}).status_code == 403
    c.cookies.clear()
    for url in (ISSUES, path, CORRECTIONS + str(uuid4())):
        assert_error(c.get(url), 401, "AUTH_REQUIRED")
        assert_error(c.get(url, headers={"Authorization": "Bearer fake"}), 403, "SCOPE_FORBIDDEN")
    assert_error(
        c.post(
            IMPORT,
            json={"manifest_id": "knowledge-review-1"},
            headers={"Authorization": "Bearer fake"},
        ),
        403,
        "SCOPE_FORBIDDEN",
    )


@pytest.mark.fresh_database
def test_downgrade_preserves_decisions(active, migration_command):
    import subprocess

    path, approval = opened(active)
    assert active.post(path + "/decisions", json=approval).status_code == 200
    result = subprocess.run(
        migration_command[:-2] + ["downgrade", "0021_llm_execution"],
        capture_output=True,
    )
    assert result.returncode and b"Cannot discard review history" in result.stderr
    assert active.get(path).json()["status"] == "APPROVED"
