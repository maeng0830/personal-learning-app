"""지식 export의 스냅샷 내부 계약을 검증합니다. DB 상태·출제 허가는 별도입니다."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_METADATA_BYTES = 8 * 1024
MAX_OBJECTS = 10_000
MAX_REVISION = 2**63 - 1
MANIFEST_ID_PATTERN = r"\A[a-z][a-z0-9_]{0,31}-[a-z0-9][a-z0-9_-]{0,94}\z"

Identifier = Annotated[str, Field(pattern=r"\A[A-Za-z0-9][A-Za-z0-9:._-]{0,127}\z")]
Digest = Annotated[str, Field(pattern=r"\A[0-9a-f]{64}\z")]
Revision = Annotated[int, Field(ge=1, le=MAX_REVISION)]
type JsonArray[T] = Annotated[tuple[T, ...], Field(strict=False)]
Objective = Literal["RECALL", "UNDERSTAND", "COMPARE", "APPLY", "ANALYZE"]


class ExportValidationError(ValueError):
    """입력·파일 경로·본문을 포함하지 않는 도메인 오류입니다."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _utc_datetime(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:Z|\+00:00)",
        value,
    ):
        raise ValueError("UTC RFC 3339 timestamp required")
    return datetime.fromisoformat(value)


UtcTimestamp = Annotated[datetime, BeforeValidator(_utc_datetime)]


def _require_unique(values) -> None:
    if len(values) != len(set(values)):
        raise ValueError("Duplicate identifier or reference")


class ExportModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class ExportScope(ExportModel):
    scope_key: Annotated[str, Field(pattern=r"\A[a-z][a-z0-9_]{0,31}\z")]
    vault_id: Identifier
    scope_id: Identifier
    relative_dir: Annotated[str, Field(min_length=1, max_length=512)]

    @field_validator("relative_dir")
    @classmethod
    def relative_directory(cls, value: str) -> str:
        if (
            any(part in {"", ".", ".."} for part in value.split("/"))
            or "\\" in value
            or "\x00" in value
            or len(value.encode("utf-8")) > 2048
        ):
            raise ValueError("Export-relative directory required")
        return value


class ExportMetadata(ExportModel):
    metadata_schema_version: Annotated[int, Field(ge=1, le=1)]
    manifest_id: Annotated[str, Field(pattern=MANIFEST_ID_PATTERN)]
    manifest_sha256: Digest
    size_bytes: Annotated[int, Field(ge=1, le=MAX_MANIFEST_BYTES)]


class Concept(ExportModel):
    concept_id: Identifier
    title: Annotated[str, Field(min_length=1, max_length=256)]
    domain: Annotated[str, Field(min_length=1, max_length=128)]
    learning_objectives: Annotated[JsonArray[Objective], Field(min_length=1)]
    importance: Annotated[int, Field(ge=1, le=5)]

    @field_validator("learning_objectives")
    @classmethod
    def unique_objectives(cls, value):
        _require_unique(value)
        return value


class SourceSnapshot(ExportModel):
    source_snapshot_id: Identifier
    source_id: Identifier
    source_revision: Revision
    source_content_hash: Digest
    source_path: Annotated[str, Field(min_length=1, max_length=1024)]


class Qualifiers(ExportModel):
    technology: Annotated[str, Field(min_length=1, max_length=512)]
    version_scope: Annotated[str, Field(min_length=1, max_length=512)]
    context: Annotated[str, Field(min_length=1, max_length=512)]


class StudyDeclaration(ExportModel):
    provenance: Literal["USER_AUTHORED", "USER_APPROVED", "AGENT_RESEARCHED", "EXTERNAL_IMPORTED"]
    quiz_eligible: bool
    claim_content_hash: Digest
    source_snapshot_ids: Annotated[JsonArray[Identifier], Field(max_length=32)]

    @model_validator(mode="after")
    def references(self) -> Self:
        _require_unique(self.source_snapshot_ids)
        if self.provenance == "USER_AUTHORED" and not self.source_snapshot_ids:
            raise ValueError("User-authored knowledge requires a source")
        return self


class Evidence(ExportModel):
    evidence_id: Identifier
    kind: Literal["OFFICIAL_DOCUMENT", "SPECIFICATION", "REPRODUCIBLE_TEST", "OTHER"]
    reference: Annotated[str, Field(min_length=1, max_length=2048)]
    excerpt: Annotated[str, Field(min_length=1, max_length=16384)]

    @field_validator("reference", "excerpt")
    @classmethod
    def nonblank_evidence(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Evidence reference and excerpt must not be blank")
        return value

    @model_validator(mode="after")
    def reference_kind(self) -> Self:
        if self.kind in {"OFFICIAL_DOCUMENT", "SPECIFICATION"}:
            parsed = urlsplit(self.reference)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or any(
                    character.isspace() or ord(character) < 32 or ord(character) == 127
                    for character in self.reference
                )
            ):
                raise ValueError("HTTPS document reference required")
            # URL을 가져오지는 않지만 잘못된 포트 표현도 URL로 받아들이지 않습니다.
            _ = parsed.port
        return self


class Verification(ExportModel):
    record_id: Identifier | None
    revision: Annotated[int, Field(ge=0, le=MAX_REVISION)]
    claim_content_hash: Digest
    status: Literal["UNVERIFIED", "VERIFIED", "CONTRADICTED", "NEEDS_REVIEW", "OUTDATED"]
    checked_at: UtcTimestamp | None
    valid_until: UtcTimestamp | None
    evidence: JsonArray[Evidence]

    @model_validator(mode="after")
    def state(self) -> Self:
        if self.revision == 0:
            if (
                self.status != "UNVERIFIED"
                or self.record_id is not None
                or self.checked_at is not None
                or self.valid_until is not None
                or self.evidence
            ):
                raise ValueError("Invalid initial verification")
        elif self.record_id is None or self.checked_at is None:
            raise ValueError("Verification record and timestamp required")
        if (
            self.valid_until is not None
            and self.checked_at is not None
            and self.valid_until < self.checked_at
        ):
            raise ValueError("Evidence expiry precedes verification")
        if self.status == "VERIFIED" and not any(
            evidence.kind != "OTHER" for evidence in self.evidence
        ):
            raise ValueError("Qualifying verification evidence required")
        return self


class Claim(ExportModel):
    claim_id: Identifier
    concept_id: Identifier
    statement: Annotated[str, Field(min_length=1, max_length=8192)]
    qualifiers: Qualifiers
    claim_content_hash: Digest
    active: bool
    study: StudyDeclaration
    verification: Verification
    blocking_issue_refs: Annotated[JsonArray[Identifier], Field(max_length=64)]

    @model_validator(mode="after")
    def content(self) -> Self:
        if not self.statement.strip():
            raise ValueError("Claim statement must not be blank")
        projection = {
            "concept_id": self.concept_id,
            "statement": self.statement,
            "qualifiers": self.qualifiers.model_dump(),
        }
        content_hash = hashlib.sha256(
            json.dumps(
                projection,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        if self.claim_content_hash != content_hash:
            raise PydanticCustomError("claim_hash_mismatch", "Claim hash mismatch")
        if (
            self.verification.status == "VERIFIED" or self.verification.revision == 0
        ) and self.verification.claim_content_hash != content_hash:
            raise ValueError("Verification does not describe current content")
        _require_unique(self.blocking_issue_refs)
        return self


class KnowledgeSnapshot(ExportModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    manifest_id: Annotated[str, Field(pattern=MANIFEST_ID_PATTERN)]
    vault_id: Identifier
    scope_id: Identifier
    export_revision: Revision
    generated_at: UtcTimestamp
    sync_mode: Literal["FULL"]
    complete: bool
    concepts: JsonArray[Concept]
    source_snapshots: JsonArray[SourceSnapshot]
    claims: JsonArray[Claim]

    @model_validator(mode="after")
    def full_snapshot(self) -> Self:
        if not self.complete:
            raise ValueError("Complete FULL snapshot required")
        concept_ids = tuple(item.concept_id for item in self.concepts)
        source_ids = tuple(item.source_snapshot_id for item in self.source_snapshots)
        _require_unique(concept_ids)
        _require_unique(source_ids)
        _require_unique(tuple(item.claim_id for item in self.claims))
        _require_unique(
            tuple(
                item.verification.record_id for item in self.claims if item.verification.record_id
            )
        )
        _require_unique(
            tuple(e.evidence_id for claim in self.claims for e in claim.verification.evidence)
        )
        concepts, sources = set(concept_ids), set(source_ids)
        for claim in self.claims:
            if (
                claim.concept_id not in concepts
                or not set(claim.study.source_snapshot_ids) <= sources
            ):
                raise ValueError("Snapshot reference is missing")
        return self


@dataclass(frozen=True)
class ValidatedExport:
    snapshot: KnowledgeSnapshot
    metadata: ExportMetadata


def check_manifest_id(manifest_id: str, scope: ExportScope) -> None:
    if (
        not isinstance(manifest_id, str)
        or not re.fullmatch(MANIFEST_ID_PATTERN, manifest_id)
        or manifest_id.split("-", 1)[0] != scope.scope_key
    ):
        raise ExportValidationError("INVALID_INPUT")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_number(value: str):
    raise ValueError("Non-integer JSON number")


def _decode_json(raw: bytes, limit: int, version_field: str) -> dict:
    if len(raw) > limit:
        raise ExportValidationError("INPUT_TOO_LARGE")
    try:
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
        if not isinstance(document, dict):
            raise ValueError("JSON object required")
        pending = [document]
        while pending:
            value = pending.pop()
            if isinstance(value, str):
                if "\x00" in value:
                    raise ValueError("NUL is forbidden")
                value.encode("utf-8")
            elif isinstance(value, dict):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
    except ValueError, RecursionError:
        raise ExportValidationError("EXPORT_INVALID") from None
    version = document.get(version_field)
    if type(version) is int and version != 1:
        raise ExportValidationError("UNSUPPORTED_SCHEMA")
    return document


def parse_export(
    manifest_raw: bytes, metadata_raw: bytes, *, scope: ExportScope, manifest_id: str, now: datetime
) -> ValidatedExport:
    """동일 원문 bytes를 검증하며 now는 호출자가 확보한 UTC 기준 시각입니다."""
    check_manifest_id(manifest_id, scope)
    if now.tzinfo is None or now.utcoffset() != timedelta(0):
        raise ExportValidationError("INVALID_INPUT")
    try:
        metadata = ExportMetadata.model_validate(
            _decode_json(metadata_raw, MAX_METADATA_BYTES, "metadata_schema_version")
        )
        if metadata.manifest_id != manifest_id:
            raise ValueError("Manifest identity mismatch")
        if len(manifest_raw) > MAX_MANIFEST_BYTES:
            raise ExportValidationError("INPUT_TOO_LARGE")
        if (
            metadata.size_bytes != len(manifest_raw)
            or metadata.manifest_sha256 != hashlib.sha256(manifest_raw).hexdigest()
        ):
            raise ExportValidationError("HASH_MISMATCH")
        document = _decode_json(manifest_raw, MAX_MANIFEST_BYTES, "schema_version")
        count = sum(
            len(value)
            for key in ("concepts", "source_snapshots", "claims")
            if isinstance(value := document.get(key), list)
        )
        if isinstance(claims := document.get("claims"), list):
            for claim in claims:
                if isinstance(claim, dict) and isinstance(v := claim.get("verification"), dict):
                    if isinstance(evidence := v.get("evidence"), list):
                        count += len(evidence)
        if count > MAX_OBJECTS:
            raise ExportValidationError("INPUT_TOO_LARGE")
        snapshot = KnowledgeSnapshot.model_validate(document)
        if (
            snapshot.manifest_id != manifest_id
            or snapshot.vault_id != scope.vault_id
            or snapshot.scope_id != scope.scope_id
        ):
            raise ValueError("Registered scope mismatch")
        if any(
            claim.verification.checked_at is not None and claim.verification.checked_at > now
            for claim in snapshot.claims
        ):
            raise ValueError("Future verification timestamp")
    except ExportValidationError:
        raise
    except ValidationError as error:
        if any(
            item["type"] == "claim_hash_mismatch"
            for item in error.errors(include_input=False, include_context=False)
        ):
            raise ExportValidationError("HASH_MISMATCH") from None
        raise ExportValidationError("EXPORT_INVALID") from None
    except ValueError:
        raise ExportValidationError("EXPORT_INVALID") from None
    return ValidatedExport(snapshot=snapshot, metadata=metadata)
