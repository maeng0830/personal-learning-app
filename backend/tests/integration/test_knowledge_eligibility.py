import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from knowledge_helpers import SCOPE, assert_error, document, publish
from sqlalchemy import event, func, literal, text
from sqlalchemy.orm import Session

from personal_learning_app import knowledge_eligibility as gate
from personal_learning_app.api import knowledge as api
from personal_learning_app.auth import AdminSession
from personal_learning_app.knowledge_models import KnowledgeClaim, KnowledgeConcept, KnowledgeScope

pytestmark = pytest.mark.integration
CLAIM = "claim:demo:ready-only"
PATH = f"/api/v1/knowledge/scopes/knowledge/claims/{CLAIM}/eligibility"
IMPORTS = "/api/v1/knowledge/imports"


@pytest.fixture
def eligibility_client(signed_in):
    assert signed_in.post("/api/v1/knowledge/scopes", json=SCOPE.model_dump()).status_code == 201
    return signed_in


def apply_export(client, value):
    publish(client, value)
    response = client.post(IMPORTS, json={"manifest_id": value["manifest_id"]})
    assert response.status_code == 201, response.text
    return response.json()


def lookup(client, objective="RECALL", path=PATH):
    response = client.get(path, params={"objective": objective})
    assert response.status_code == 200, response.text
    return response.json()


def test_allowed_query_is_read_only_and_uses_one_knowledge_snapshot(
    eligibility_client, migrated_engine, monkeypatch
):
    first = apply_export(eligibility_client, document())
    token = eligibility_client.cookies["pla_session"]
    with Session(migrated_engine) as session:
        auth = session.get(AdminSession, sha256(token.encode()).digest())
        expires_at = auth.expires_at
        scope = session.get(KnowledgeScope, "knowledge")
        before = (scope.sync_state, scope.current_import_id, scope.configuration_version)

    def no_io(*args, **kwargs):
        pytest.fail("Eligibility lookup must not start import or read files")

    for name in ("load_export", "start_import", "finish_import", "fail_import"):
        monkeypatch.setattr(api, name, no_io)
    queries = []

    def record(connection, cursor, statement, parameters, context, many):
        if "FROM knowledge_scopes" in statement:
            queries.append(statement)

    engine = eligibility_client.app.state.database.engine
    event.listen(engine, "before_cursor_execute", record)
    eligibility_client.headers.pop("Origin")
    eligibility_client.headers.pop("X-CSRF-Token")
    try:
        response = eligibility_client.get(PATH, params={"objective": "RECALL"})
    finally:
        event.remove(engine, "before_cursor_execute", record)
    result = response.json()
    assert response.status_code == 200 and result["eligible"] and result["reasons"] == []
    assert result["head_import_id"] == result["claim_import_id"] == first["import_id"]
    assert result["claim_content_hash"] == document()["claims"][0]["claim_content_hash"]
    assert result["verification_revision"] == 1
    assert datetime.fromisoformat(result["evaluated_at"]).utcoffset() == timedelta(0)
    assert len(queries) == 1 and "FOR UPDATE" not in queries[0]
    assert response.headers["cache-control"] == "no-store" and "set-cookie" not in response.headers
    for private in (token, "statement", "excerpt", "source_path", "lease_token", "csrf_token"):
        assert private not in response.text
    with Session(migrated_engine) as session:
        assert session.get(AdminSession, sha256(token.encode()).digest()).expires_at == expires_at
        scope = session.get(KnowledgeScope, "knowledge")
        assert (scope.sync_state, scope.current_import_id, scope.configuration_version) == before
        assert scope.lease_token is None


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("not_studied", ["NOT_STUDIED"]),
        ("agent", ["NOT_STUDIED"]),
        ("external", ["NOT_STUDIED"]),
        ("approval", ["APPROVAL_REQUIRED"]),
        ("study_hash", ["STUDY_CONTENT_CHANGED"]),
        ("unverified", ["NOT_VERIFIED"]),
        ("contradicted", ["NOT_VERIFIED"]),
        ("review", ["NOT_VERIFIED"]),
        ("outdated", ["NOT_VERIFIED"]),
        ("blocked", ["BLOCKING_ISSUE"]),
        ("inactive", ["CLAIM_INACTIVE"]),
        ("objective", ["OBJECTIVE_NOT_ALLOWED"]),
    ],
)
def test_gate_rejects_each_independent_condition(eligibility_client, kind, expected):
    value = document()
    claim = value["claims"][0]
    match kind:
        case "not_studied":
            claim["study"]["quiz_eligible"] = False
        case "agent" | "external" | "approval":
            claim["study"]["provenance"] = {
                "agent": "AGENT_RESEARCHED",
                "external": "EXTERNAL_IMPORTED",
                "approval": "USER_APPROVED",
            }[kind]
        case "study_hash":
            claim["study"]["claim_content_hash"] = "0" * 64
        case "unverified":
            claim["verification"].update(
                record_id=None,
                revision=0,
                status="UNVERIFIED",
                checked_at=None,
                valid_until=None,
                evidence=[],
            )
        case "contradicted" | "review" | "outdated":
            claim["verification"]["status"] = {
                "contradicted": "CONTRADICTED",
                "review": "NEEDS_REVIEW",
                "outdated": "OUTDATED",
            }[kind]
        case "blocked":
            claim["blocking_issue_refs"] = ["issue:demo:blocked"]
        case "inactive":
            claim["active"] = False
    apply_export(eligibility_client, value)
    result = lookup(eligibility_client, "APPLY" if kind == "objective" else "RECALL")
    assert not result["eligible"] and result["reasons"] == expected


@pytest.mark.parametrize("offset,allowed", [(-1, False), (0, False), (1, True)])
def test_evidence_expiry_uses_database_clock_and_strict_boundary(
    eligibility_client, monkeypatch, offset, allowed
):
    now = datetime(2026, 11, 29, 1, tzinfo=UTC)
    value = document()
    value["claims"][0]["verification"]["valid_until"] = (
        now + timedelta(seconds=offset)
    ).isoformat()
    apply_export(eligibility_client, value)
    monkeypatch.setattr(
        gate,
        "func",
        SimpleNamespace(array_agg=func.array_agg, clock_timestamp=lambda: literal(now)),
    )
    result = lookup(eligibility_client)
    assert result["eligible"] is allowed
    assert result["reasons"] == ([] if allowed else ["EVIDENCE_EXPIRED"])
    assert datetime.fromisoformat(result["evaluated_at"]) == now


def test_reasons_have_stable_order_and_do_not_implicitly_approve(eligibility_client):
    value = document()
    claim = value["claims"][0]
    claim["study"].update(
        provenance="USER_APPROVED", quiz_eligible=False, claim_content_hash="0" * 64
    )
    claim["verification"]["status"] = "NEEDS_REVIEW"
    claim["blocking_issue_refs"] = ["issue:demo:blocked"]
    apply_export(eligibility_client, value)
    assert (
        eligibility_client.patch(
            "/api/v1/knowledge/scopes/knowledge",
            json={"expected_configuration_version": 1, "enabled": False},
        ).status_code
        == 200
    )
    for _ in range(2):
        result = lookup(eligibility_client, "ANALYZE")
        assert not result["eligible"]
        assert result["reasons"] == [
            "SCOPE_DISABLED",
            "OBJECTIVE_NOT_ALLOWED",
            "NOT_STUDIED",
            "STUDY_CONTENT_CHANGED",
            "APPROVAL_REQUIRED",
            "NOT_VERIFIED",
            "BLOCKING_ISSUE",
        ]


def test_missing_full_claim_and_old_noop_do_not_restore_eligibility(eligibility_client):
    first = apply_export(eligibility_client, document())
    last = apply_export(eligibility_client, document(43, empty=True))
    repeat = eligibility_client.post(IMPORTS, json={"manifest_id": "knowledge-r42"})
    assert repeat.status_code == 200
    result = lookup(eligibility_client)
    assert not result["eligible"] and result["reasons"] == ["CLAIM_INACTIVE"]
    assert result["head_import_id"] == last["import_id"]
    assert result["claim_import_id"] == first["import_id"]


def test_failed_sync_and_reactivation_do_not_restore_eligibility(eligibility_client):
    apply_export(eligibility_client, document())
    assert_error(
        eligibility_client.post(IMPORTS, json={"manifest_id": "knowledge-r43"}),
        404,
        "MANIFEST_NOT_FOUND",
    )
    for enabled, version in ((False, 1), (True, 2)):
        assert (
            eligibility_client.patch(
                "/api/v1/knowledge/scopes/knowledge",
                json={"expected_configuration_version": version, "enabled": enabled},
            ).status_code
            == 200
        )
    result = lookup(eligibility_client)
    assert not result["eligible"] and result["reasons"] == ["SYNC_NOT_READY"]
    apply_export(eligibility_client, document(43))
    assert lookup(eligibility_client)["eligible"]


def test_current_verification_and_persisted_blocks_are_rechecked(eligibility_client):
    value = document()
    value["claims"][0]["blocking_issue_refs"] = ["issue:demo:blocked"]
    apply_export(eligibility_client, value)
    newer = document(43)
    newer["claims"][0]["verification"].update(
        status="OUTDATED", revision=2, record_id="verification:demo:ready-only:2"
    )
    latest = apply_export(eligibility_client, newer)
    result = lookup(eligibility_client)
    assert not result["eligible"]
    assert result["reasons"] == ["NOT_VERIFIED", "BLOCKING_ISSUE"]
    assert result["claim_import_id"] == result["head_import_id"] == latest["import_id"]
    assert result["verification_revision"] == 2


def test_disabled_concept_and_identity_without_version_are_rejected(
    eligibility_client, migrated_engine
):
    apply_export(eligibility_client, document())
    with Session(migrated_engine) as session, session.begin():
        session.get(KnowledgeConcept, (SCOPE.vault_id, "concept:demo:ready")).active = False
        session.add(KnowledgeClaim(vault_id=SCOPE.vault_id, claim_id="claim:empty"))
    assert lookup(eligibility_client)["reasons"] == ["CLAIM_INACTIVE"]
    result = lookup(eligibility_client, path=PATH.replace(CLAIM, "claim:empty"))
    assert not result["eligible"] and result["reasons"] == ["CLAIM_INACTIVE"]
    assert result["claim_content_hash"] is None


@pytest.mark.parametrize("scope_path", ["unknown", "knowledge"])
def test_unknown_scope_or_claim_is_safe(eligibility_client, scope_path):
    path = PATH.replace("/knowledge/claims/", f"/{scope_path}/claims/")
    assert_error(
        eligibility_client.get(path, params={"objective": "RECALL"}),
        404,
        "SCOPE_NOT_FOUND" if scope_path == "unknown" else "CLAIM_NOT_FOUND",
    )


@pytest.mark.parametrize(
    "query",
    [
        "",
        "objective=private-note",
        "objective=RECALL&objective=APPLY",
        "objective=RECALL&path=private-note",
    ],
)
def test_invalid_query_never_echoes_input(eligibility_client, query):
    response = eligibility_client.get(PATH + ("?" + query if query else ""))
    assert_error(response, 422, "INVALID_INPUT")
    assert "private-note" not in response.text and "detail" not in response.json()


@pytest.mark.parametrize("kind", ["missing", "expired", "logout", "bearer", "mixed"])
def test_lookup_requires_only_valid_admin_session(signed_in, migrated_engine, kind):
    if kind == "missing":
        signed_in.cookies.clear()
    elif kind == "expired":
        with migrated_engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE admin_sessions SET created_at=clock_timestamp()-interval '8 days', "
                    "expires_at=clock_timestamp()-interval '1 day'"
                )
            )
    elif kind == "logout":
        assert signed_in.post("/api/v1/auth/logout", json={}).status_code == 204
    else:
        signed_in.headers["Authorization"] = "Bearer private-token"
        if kind == "bearer":
            signed_in.cookies.clear()
    code = (
        "AMBIGUOUS_AUTH"
        if kind == "mixed"
        else "SCOPE_FORBIDDEN"
        if kind == "bearer"
        else "AUTH_REQUIRED"
    )
    response = signed_in.get(PATH, params={"objective": "RECALL"})
    assert_error(response, 403 if kind in {"bearer", "mixed"} else 401, code)
    assert "private-token" not in response.text


def test_concurrent_import_does_not_mix_snapshots(eligibility_client):
    first = apply_export(eligibility_client, document())
    newer = document(43)
    newer["claims"][0]["verification"].update(
        status="NEEDS_REVIEW", revision=2, record_id="verification:demo:ready-only:2"
    )
    publish(eligibility_client, newer)
    engine = eligibility_client.app.state.database.engine
    imported = []

    def replace(connection, cursor, statement, parameters, context, many):
        if "FROM knowledge_scopes" in statement and not imported:
            imported.append(True)
            response = eligibility_client.post(IMPORTS, json={"manifest_id": "knowledge-r43"})
            assert response.status_code == 201

    event.listen(engine, "after_cursor_execute", replace)
    try:
        result = lookup(eligibility_client)
    finally:
        event.remove(engine, "after_cursor_execute", replace)
    assert imported
    assert result["eligible"] and result["head_import_id"] == first["import_id"]
    assert result["claim_import_id"] == first["import_id"]
    assert lookup(eligibility_client)["reasons"] == ["NOT_VERIFIED"]


def test_content_change_does_not_inherit_previous_study_declaration(eligibility_client):
    first = apply_export(eligibility_client, document())
    newer = document(43)
    claim = newer["claims"][0]
    claim["statement"] += " 이 문장은 새 내용입니다."
    digest = sha256(
        json.dumps(
            {key: claim[key] for key in ("concept_id", "statement", "qualifiers")},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
    claim["claim_content_hash"] = digest
    claim["verification"].update(
        claim_content_hash=digest, revision=2, record_id="verification:demo:ready-only:2"
    )
    apply_export(eligibility_client, newer)
    result = lookup(eligibility_client)
    assert result["claim_content_hash"] == digest
    assert result["claim_import_id"] != first["import_id"]
    assert not result["eligible"] and result["reasons"] == ["STUDY_CONTENT_CHANGED"]


def test_scope_move_requires_current_scope_head(eligibility_client):
    apply_export(eligibility_client, document())
    apply_export(eligibility_client, document(43, empty=True))
    assert (
        eligibility_client.post(
            "/api/v1/knowledge/scopes",
            json={**SCOPE.model_dump(), "scope_key": "other", "scope_id": "scope:other"},
        ).status_code
        == 201
    )
    newer = document(44)
    newer.update(manifest_id="other-r44", scope_id="scope:other")
    apply_export(eligibility_client, newer)
    old = lookup(eligibility_client)
    assert not old["eligible"] and old["reasons"] == ["CLAIM_INACTIVE"]
    assert lookup(eligibility_client, path=PATH.replace("/knowledge/claims/", "/other/claims/"))[
        "eligible"
    ]


def test_identical_claim_id_in_other_vault_does_not_count_as_known(eligibility_client):
    apply_export(eligibility_client, document())
    assert (
        eligibility_client.post(
            "/api/v1/knowledge/scopes",
            json={**SCOPE.model_dump(), "scope_key": "other", "vault_id": "vault:other"},
        ).status_code
        == 201
    )
    path = PATH.replace("/knowledge/claims/", "/other/claims/")
    assert_error(
        eligibility_client.get(path, params={"objective": "RECALL"}), 404, "CLAIM_NOT_FOUND"
    )


def test_in_progress_import_blocks_new_eligibility(eligibility_client, monkeypatch):
    apply_export(eligibility_client, document())
    publish(eligibility_client, document(43))
    original = api.load_export

    def while_reading(*args, **kwargs):
        result = lookup(eligibility_client)
        assert not result["eligible"] and result["reasons"] == ["SYNC_NOT_READY"]
        return original(*args, **kwargs)

    monkeypatch.setattr(api, "load_export", while_reading)
    assert (
        eligibility_client.post(IMPORTS, json={"manifest_id": "knowledge-r43"}).status_code == 201
    )
    assert lookup(eligibility_client)["eligible"]


@pytest.mark.parametrize("replacement", ["/BAD/claims/", "/knowledge/claims/private%20note/"])
def test_invalid_path_identifiers_never_echo_input(eligibility_client, replacement):
    path = PATH.replace("/knowledge/claims/", replacement)
    if "private" in replacement:
        path = PATH.replace(CLAIM, "private%20note")
    response = eligibility_client.get(path, params={"objective": "RECALL"})
    assert_error(response, 422, "INVALID_INPUT")
    assert "private" not in response.text and "detail" not in response.json()
