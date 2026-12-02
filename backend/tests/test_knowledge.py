import json
from datetime import datetime

import pytest
from knowledge_helpers import EXAMPLES, NOW, SCOPE, encoded_export, example_document, metadata_for
from pydantic import ValidationError

from personal_learning_app.knowledge import (
    MAX_MANIFEST_BYTES,
    MAX_METADATA_BYTES,
    MAX_OBJECTS,
    ExportValidationError,
    parse_export,
)


def parse_document(document):
    return parse_export(
        *encoded_export(document), scope=SCOPE, manifest_id=document["manifest_id"], now=NOW
    )


@pytest.mark.parametrize("name", ["knowledge-r42", "knowledge-r43"])
def test_published_examples_and_hashes(name):
    result = parse_export(
        (EXAMPLES / f"{name}.json").read_bytes(),
        (EXAMPLES / f"{name}.meta.json").read_bytes(),
        scope=SCOPE,
        manifest_id=name,
        now=NOW,
    )
    assert result.snapshot.export_revision == (42 if name.endswith("42") else 43)
    assert len(result.snapshot.claims) == (1 if name.endswith("42") else 0)
    if result.snapshot.claims:
        assert result.snapshot.claims[0].claim_content_hash == (
            "ac5f8c4deac8bfd5532ebcd60923990260a0ef0724e3769b3156e66f965a191c"
        )


@pytest.mark.parametrize(
    "path,value",
    [
        (("schema_version",), True),
        (("schema_version",), "1"),
        (("export_revision",), True),
        (("export_revision",), "42"),
        (("export_revision",), 42.0),
        (("export_revision",), 0),
        (("export_revision",), 2**63),
        (("complete",), 1),
        (("complete",), False),
        (("sync_mode",), "DELTA"),
        (("vault_id",), "vault:other"),
        (("scope_id",), "scope:other"),
        (("concepts", 0, "importance"), True),
        (("concepts", 0, "importance"), 6),
        (("concepts", 0, "learning_objectives"), []),
        (("concepts", 0, "learning_objectives"), ["RECALL", "RECALL"]),
        (("concepts", 0, "learning_objectives"), ["UNKNOWN"]),
        (("claims", 0, "active"), "true"),
        (("claims", 0, "statement"), "  \n"),
        (("claims", 0, "concept_id"), "concept:absent"),
        (("claims", 0, "study", "source_snapshot_ids"), ["snapshot:absent"]),
        (("claims", 0, "study", "source_snapshot_ids"), []),
        (("claims", 0, "study", "source_snapshot_ids"), ["snapshot:demo:states:1"] * 2),
        (("claims", 0, "study", "quiz_eligible"), 1),
        (("claims", 0, "blocking_issue_refs"), ["issue:1"] * 2),
        (("claims", 0, "verification", "revision"), True),
        (("claims", 0, "verification", "record_id"), None),
        (("claims", 0, "verification", "checked_at"), None),
        (("claims", 0, "verification", "checked_at"), "2026-11-30T00:00:00Z"),
        (("claims", 0, "verification", "checked_at"), "2026-11-28T23:55:00"),
        (("claims", 0, "verification", "checked_at"), "2026-11-29T08:55:00+09:00"),
        (("claims", 0, "verification", "checked_at"), "2026-11-28"),
        (("claims", 0, "verification", "valid_until"), "2026-11-28T00:00:00Z"),
        (("claims", 0, "verification", "evidence"), []),
        (("claims", 0, "verification", "evidence", 0, "kind"), "OTHER"),
        (("claims", 0, "verification", "claim_content_hash"), "0" * 64),
        (("source_snapshots", 0, "source_content_hash"), "F" * 64),
        (("source_snapshots", 0, "source_revision"), 1.0),
        (("concepts", 0, "concept_id"), "concept:demo:ready\n"),
    ],
)
def test_invalid_types_states_and_references(path, value):
    document = example_document()
    target = document
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ExportValidationError):
        parse_document(document)


@pytest.mark.parametrize("collection", ["concepts", "source_snapshots", "claims"])
def test_duplicate_id_rejected(collection):
    document = example_document()
    document[collection].append(document[collection][0].copy())
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_document(document)


@pytest.mark.parametrize("where", ["manifest", "metadata"])
def test_requested_id_must_match_both_documents(where):
    document = example_document()
    if where == "manifest":
        document["manifest_id"] = "knowledge-other"
    raw, metadata = encoded_export(document)
    meta = json.loads(metadata)
    meta["manifest_id"] = "knowledge-other" if where == "metadata" else "knowledge-r42"
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_export(
            raw, json.dumps(meta).encode(), scope=SCOPE, manifest_id="knowledge-r42", now=NOW
        )


@pytest.mark.parametrize("collection", ["concepts", "source_snapshots"])
def test_references_must_exist_in_this_full_snapshot(collection):
    document = example_document()
    document[collection] = []
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_document(document)


@pytest.mark.parametrize("field", ["record_id", "evidence_id"])
def test_verification_ids_cannot_be_reused_by_another_claim(field):
    document = example_document()
    second = json.loads(json.dumps(document["claims"][0]))
    second["claim_id"] = "claim:demo:second"
    if field == "record_id":
        second["verification"]["evidence"][0]["evidence_id"] = "evidence:demo:second"
    else:
        second["verification"]["record_id"] = "verification:demo:second"
    document["claims"].append(second)
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_document(document)


@pytest.mark.parametrize(
    "field,value",
    [
        ("metadata_schema_version", True),
        ("size_bytes", True),
        ("manifest_sha256", "F" * 64),
        ("unsupported", "private-content"),
    ],
)
def test_metadata_is_strict(field, value):
    raw, metadata = encoded_export(example_document())
    meta = json.loads(metadata)
    meta[field] = value
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_export(
            raw, json.dumps(meta).encode(), scope=SCOPE, manifest_id="knowledge-r42", now=NOW
        )


@pytest.mark.parametrize("location", [(), ("claims", 0), ("claims", 0, "qualifiers")])
def test_unknown_fields_rejected_without_exposing_content(location):
    document = example_document()
    target = document
    for key in location:
        target = target[key]
    marker = "private-value-never-in-errors"
    target["unsupported"] = marker
    with pytest.raises(ExportValidationError) as error:
        parse_document(document)
    assert str(error.value) == "EXPORT_INVALID"
    assert marker not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b"[]",
        b"null",
        b"\xff",
        b"\xef\xbb\xbf{}",
        b"{",
        b"[" * 2000,
        b'{"schema_version":1,"schema_version":1}',
        b'{"schema_version":1,"nested":{"a":1,"a":2}}',
        b'{"schema_version":1,"nested":NaN}',
        b'{"schema_version":1,"nested":Infinity}',
        b'{"schema_version":1,"nested":1e999}',
        b'{"schema_version":2,"nested":1.5}',
        b'{"schema_version":1,"nested":"\\ud800"}',
        b'{"schema_version":1,"nested":"\\u0000"}',
        b'{"schema_version":1,"\\udfff":0}',
    ],
)
def test_malformed_json_rejected(raw):
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_export(raw, metadata_for(raw), scope=SCOPE, manifest_id="knowledge-r42", now=NOW)


@pytest.mark.parametrize("field", ["schema_version", "metadata_schema_version"])
def test_unsupported_version(field):
    document = example_document()
    raw, metadata = encoded_export(document)
    if field == "schema_version":
        document[field] = 2
        raw, metadata = encoded_export(document)
    else:
        meta = json.loads(metadata)
        meta[field] = 2
        metadata = json.dumps(meta).encode()
    with pytest.raises(ExportValidationError, match="UNSUPPORTED_SCHEMA"):
        parse_export(raw, metadata, scope=SCOPE, manifest_id="knowledge-r42", now=NOW)


@pytest.mark.parametrize(
    "change", ["whitespace", "same_size", "claim_hash", "statement", "qualifiers"]
)
def test_raw_and_claim_hash_mismatches(change):
    document = example_document()
    raw, metadata = encoded_export(document)
    if change == "whitespace":
        raw += b" "
    elif change == "same_size":
        changed = raw.replace(b'"importance": 3', b'"importance": 4')
        assert changed != raw and len(changed) == len(raw)
        raw = changed
    else:
        claim = document["claims"][0]
        if change == "claim_hash":
            claim["claim_content_hash"] = "0" * 64
        elif change == "statement":
            claim["statement"] += " "
        else:
            claim["qualifiers"]["version_scope"] = "demo-v2"
        raw, metadata = encoded_export(document)
    with pytest.raises(ExportValidationError, match="HASH_MISMATCH"):
        parse_export(raw, metadata, scope=SCOPE, manifest_id="knowledge-r42", now=NOW)


def test_raw_format_and_unicode_escaping_do_not_change_claim_identity():
    document = example_document()
    raw = json.dumps(document, ensure_ascii=True, sort_keys=True, indent=2).encode()
    result = parse_export(raw, metadata_for(raw), scope=SCOPE, manifest_id="knowledge-r42", now=NOW)
    assert (
        result.snapshot.claims[0].claim_content_hash == document["claims"][0]["claim_content_hash"]
    )


@pytest.mark.parametrize("status", ["UNVERIFIED", "CONTRADICTED", "NEEDS_REVIEW", "OUTDATED"])
def test_non_eligible_knowledge_is_preserved(status):
    document = example_document()
    claim = document["claims"][0]
    claim["active"] = False
    claim["study"]["provenance"] = "AGENT_RESEARCHED"
    claim["study"]["quiz_eligible"] = False
    claim["study"]["claim_content_hash"] = "0" * 64
    claim["verification"]["status"] = status
    claim["verification"]["claim_content_hash"] = "0" * 64
    claim["verification"]["evidence"] = []
    claim["blocking_issue_refs"] = ["issue:demo:blocked"]
    parsed = parse_document(document).snapshot.claims[0]
    assert parsed.verification.status == status
    assert parsed.study.claim_content_hash == "0" * 64
    assert parsed.blocking_issue_refs == ("issue:demo:blocked",)
    assert parsed.active is False


def test_initial_unverified_and_immutable_result():
    document = example_document()
    verification = document["claims"][0]["verification"]
    verification.update(
        revision=0,
        status="UNVERIFIED",
        record_id=None,
        checked_at=None,
        valid_until=None,
        evidence=[],
    )
    result = parse_document(document)
    assert result.snapshot.claims[0].verification.revision == 0
    with pytest.raises(ValidationError):
        result.snapshot.claims[0].statement = "changed"
    assert isinstance(result.snapshot.claims, tuple)
    with pytest.raises(ValidationError):
        result.snapshot.claims[0].qualifiers.context = "changed"


@pytest.mark.parametrize(
    "kind,reference,valid",
    [
        ("OFFICIAL_DOCUMENT", "https://example.invalid/spec", True),
        ("SPECIFICATION", "https://example.invalid/spec", True),
        ("OFFICIAL_DOCUMENT", "http://example.invalid/spec", False),
        ("SPECIFICATION", "https:///missing-host", False),
        ("SPECIFICATION", "https://example.invalid/ space", False),
        ("SPECIFICATION", "https://example.invalid:bad/spec", False),
        ("SPECIFICATION", "https://example.invalid/\x01spec", False),
    ],
)
def test_evidence_url_contract(kind, reference, valid):
    document = example_document()
    document["claims"][0]["verification"]["evidence"][0].update(kind=kind, reference=reference)
    if valid:
        assert parse_document(document).snapshot.claims[0].verification.status == "VERIFIED"
    else:
        with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
            parse_document(document)


@pytest.mark.parametrize(
    "kind",
    [
        "OFFICIAL_DOCUMENT",
        "SPECIFICATION",
        "REPRODUCIBLE_TEST",
        "OTHER",
    ],
)
@pytest.mark.parametrize("field", ["reference", "excerpt"])
@pytest.mark.parametrize("blank", [" ", "\t\n", "\u3000"])
def test_evidence_reference_and_excerpt_must_not_be_blank(kind, field, blank):
    document = example_document()
    verification = document["claims"][0]["verification"]
    evidence = verification["evidence"][0]
    evidence["kind"] = kind
    if kind in {"OFFICIAL_DOCUMENT", "SPECIFICATION"}:
        evidence["reference"] = "https://example.invalid/spec"
    elif kind == "OTHER":
        verification["status"] = "NEEDS_REVIEW"
    assert parse_document(document)
    evidence[field] = blank
    with pytest.raises(ExportValidationError, match="EXPORT_INVALID"):
        parse_document(document)


def test_nonblank_evidence_preserves_original_whitespace():
    document = example_document()
    excerpt = " \n가상 상태표의 원문 근거입니다.\t "
    document["claims"][0]["verification"]["evidence"][0]["excerpt"] = excerpt
    result = parse_document(document)
    assert result.snapshot.claims[0].verification.evidence[0].excerpt == excerpt


@pytest.mark.parametrize("extra", [0, 1])
def test_manifest_byte_limit(extra):
    raw = (EXAMPLES / "knowledge-r43.json").read_bytes()
    raw += b" " * (MAX_MANIFEST_BYTES - len(raw) + extra)
    metadata = metadata_for(raw, "knowledge-r43")
    if extra:
        # Keep valid metadata to verify the independent actual-byte limit.
        metadata = (EXAMPLES / "knowledge-r43.meta.json").read_bytes()
        with pytest.raises(ExportValidationError, match="INPUT_TOO_LARGE"):
            parse_export(raw, metadata, scope=SCOPE, manifest_id="knowledge-r43", now=NOW)
    else:
        assert not parse_export(
            raw, metadata, scope=SCOPE, manifest_id="knowledge-r43", now=NOW
        ).snapshot.claims


@pytest.mark.parametrize("extra", [0, 1])
def test_metadata_byte_limit(extra):
    raw, metadata = encoded_export(example_document())
    metadata += b" " * (MAX_METADATA_BYTES - len(metadata) + extra)
    if extra:
        with pytest.raises(ExportValidationError, match="INPUT_TOO_LARGE"):
            parse_export(raw, metadata, scope=SCOPE, manifest_id="knowledge-r42", now=NOW)
    else:
        assert parse_export(raw, metadata, scope=SCOPE, manifest_id="knowledge-r42", now=NOW)


@pytest.mark.parametrize("extra", [0, 1])
def test_snapshot_object_limit(extra):
    document = example_document()
    template = document["concepts"][0]
    document["concepts"].extend(
        {**template, "concept_id": f"concept:demo:{index}"}
        for index in range(MAX_OBJECTS - 4 + extra)
    )
    if extra:
        with pytest.raises(ExportValidationError, match="INPUT_TOO_LARGE"):
            parse_document(document)
    else:
        assert len(parse_document(document).snapshot.concepts) == MAX_OBJECTS - 3


def test_caller_must_supply_utc_reference_time():
    with pytest.raises(ExportValidationError, match="INVALID_INPUT"):
        parse_export(
            *encoded_export(example_document()),
            scope=SCOPE,
            manifest_id="knowledge-r42",
            now=datetime(2026, 11, 29),
        )
