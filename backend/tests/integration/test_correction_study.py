import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from knowledge_helpers import assert_error
from sqlalchemy.orm import Session
from test_corrections import corrected, receive, report
from test_knowledge_eligibility import CLAIM, apply_export, lookup
from test_knowledge_import_api import import_client as import_client
from test_knowledge_recovery import database_state
from test_knowledge_storage import begin, parsed
from test_review import ISSUES, blocked, opened, proposal, send
from test_review import active as active

from personal_learning_app.corrections import export_requests
from personal_learning_app.knowledge_imports import finish_import
from personal_learning_app.knowledge_models import KnowledgeBlock

pytestmark = pytest.mark.integration


def decision(c, path):
    view = c.get(path)
    assert view.status_code == 200, view.text
    data = view.json()
    return dict(
        expected_version=data["issue_version"],
        import_id=data["import_id"],
        content_hash=data["current"]["content_hash"],
        confirmed=True,
    )


@pytest.fixture
def resolved(active, migrated_engine):
    c = active
    path, approval = opened(c)
    assert c.post(path + "/decisions", json=approval).status_code == 200
    study = path + "/study/" + CLAIM
    assert_error(c.get(study), 409, "REVIEW_CONFLICT")
    (request,) = export_requests(migrated_engine, "knowledge")["requests"]
    assert receive(c, report(request)) == "SYNCING"
    assert_error(c.get(study), 409, "REVIEW_CONFLICT")
    apply_export(c, corrected())
    return c, study


def next_full(rev):
    return corrected() | dict(manifest_id=f"knowledge-r{rev}", export_revision=rev)


@pytest.mark.fresh_database
def test_approval_is_explicit_idempotent_and_preserves_history(
    resolved, migrated_engine, migration_command
):
    c, path = resolved
    body = decision(c, path)
    assert not c.get(path).json()["approved"]
    assert "BLOCKING_ISSUE" in lookup(c)["reasons"]
    for field, wrong in {
        "content_hash": "f" * 64,
        "expected_version": 1,
        "confirmed": False,
        "import_id": "stale",
    }.items():
        assert_error(c.post(path, json=body | {field: wrong}), 409, "REVIEW_CONFLICT")
    assert c.post(path, json=body, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert c.post(path, json=body | {"statement": "추가"}).status_code == 422
    assert c.post(path.replace(CLAIM, "claim:other"), json=body).status_code == 404
    assert not lookup(c)["eligible"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: c.post(path, json=body).status_code, range(2))) == [200, 200]
    assert lookup(c)["eligible"]
    assert c.get(path).json()["approved"]
    db = database_state(migrated_engine)
    assert len(db["correction_study_approvals"]) == len(db["knowledge_blocks"]) == 1
    assert not db["learning_events"]
    result = subprocess.run(
        migration_command[:-2] + ["downgrade", "0023_correction_results"], capture_output=True
    )
    assert result.returncode and b"Cannot discard study approvals" in result.stderr


def test_full_version_and_content_change_require_explicit_reapproval(resolved, migrated_engine):
    c, path = resolved
    old = decision(c, path)
    full = next_full(44)
    full["claims"][0]["study"]["provenance"] = "USER_APPROVED"
    apply_export(c, full)
    assert_error(c.post(path, json=old), 409, "REVIEW_CONFLICT")
    assert "APPROVAL_REQUIRED" in lookup(c)["reasons"]
    assert c.post(path, json=decision(c, path)).status_code == 200
    assert lookup(c)["eligible"]
    apply_export(c, full | dict(manifest_id="knowledge-r45", export_revision=45))
    assert lookup(c)["eligible"]
    changed = blocked(46)
    claim = changed["claims"][0]
    claim["blocking_issue_refs"] = []
    claim["verification"].update(revision=3, record_id="verified:3")
    apply_export(c, changed)
    assert not lookup(c)["eligible"]
    view = c.get(path).json()
    assert view["confirmed"]["statement"] != view["current"]["statement"]
    assert not view["approved"]
    restored = next_full(47)
    restored["claims"][0]["verification"].update(revision=4, record_id="verified:4")
    apply_export(c, restored)
    assert not lookup(c)["eligible"]
    assert c.post(path, json=decision(c, path)).status_code == 200
    assert lookup(c)["eligible"]
    assert len(database_state(migrated_engine)["correction_study_approvals"]) == 2


@pytest.mark.parametrize("kind", ["reopened", "another", "research", "inactive"])
def test_unresolved_or_unstudied_claim_is_not_released(resolved, kind):
    c, path = resolved
    assert c.post(path, json=decision(c, path)).status_code == 200
    full = next_full(44)
    claim = full["claims"][0]
    if kind in {"reopened", "another"}:
        claim["blocking_issue_refs"] = ["issue:ttl" if kind == "reopened" else "issue:other"]
    elif kind == "research":
        claim["study"]["provenance"] = "AGENT_RESEARCHED"
    else:
        claim["active"] = False
    apply_export(c, full)
    assert not lookup(c)["eligible"]
    assert_error(c.post(path, json=decision(c, path)), 409, "REVIEW_SOURCE_CHANGED")
    if kind in {"reopened", "another"}:
        apply_export(c, next_full(45))
        assert not lookup(c)["eligible"]
        if kind == "reopened":
            assert_error(c.post(path, json=decision(c, path)), 409, "REVIEW_SOURCE_CHANGED")
        else:
            assert c.get(path).json()["other_blocks"]


def test_import_refreshes_cached_block_after_concurrent_approval(resolved, migrated_engine):
    c, path = resolved
    with Session(migrated_engine) as session, session.begin():
        block = session.get(KnowledgeBlock, ("vault:demo", CLAIM, "issue:ttl"))
        assert block.study_import_id is None
        assert c.post(path, json=decision(c, path)).status_code == 200
        assert lookup(c)["eligible"]
        full = next_full(44)
        full["claims"][0]["active"] = False
        ticket = begin(migrated_engine, full["manifest_id"])
        finish_import(session, ticket, parsed(ticket, full))
    apply_export(c, next_full(45))
    assert not lookup(c)["eligible"]
    assert not c.get(path).json()["approved"]


def test_each_claim_needs_its_own_approval(import_client, migrated_engine):
    c = import_client
    before = blocked()
    after = corrected()
    for full in (before, after):
        extra = deepcopy(full["claims"][0])
        extra["claim_id"] = "claim:other"
        extra["verification"]["record_id"] += ":other"
        for entry in extra["verification"]["evidence"]:
            entry["evidence_id"] += ":other"
        full["claims"].append(extra)
    apply_export(c, before)
    data = proposal()
    data["claims"]["claim:other"] = before["claims"][1]["claim_content_hash"]
    path = ISSUES + "/" + send(c, data).json()["id"]
    detail = c.get(path).json()
    assert (
        c.post(
            path + "/decisions",
            json=dict(
                action="APPROVE",
                expected_version=detail["version"],
                revision=1,
                patch_hash=detail["patch_hash"],
                expected_note_hash=data["patch"]["expected_note_hash"],
            ),
        ).status_code
        == 200
    )
    (request,) = export_requests(migrated_engine, "knowledge")["requests"]
    apply_export(c, after)
    assert receive(c, report(request, full=after)) == "COMPLETED"
    url = path + "/study/" + CLAIM
    assert c.post(url, json=decision(c, url)).status_code == 200
    assert lookup(c)["eligible"]
    assert not c.get(path + "/study/claim:other").json()["approved"]
