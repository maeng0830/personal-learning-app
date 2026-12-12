"""검토용 파일과 관리자의 결정을 분리하고 승인 범위만 고정합니다."""

import json
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import Field, model_validator
from sqlalchemy import select

from personal_learning_app.knowledge import (
    MANIFEST_ID_PATTERN,
    Digest,
    Evidence,
    ExportModel,
    ExportScope,
    ExportValidationError,
    Identifier,
    JsonArray,
    Revision,
    decode_manifest,
)
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.knowledge_files import read_manifest_files
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    KnowledgeClaimVersion,
    KnowledgeScope,
    KnowledgeSourceSnapshot,
    ReviewDecision,
    ReviewIssue,
    ReviewProposal,
)
from personal_learning_app.learning_models import LearningControl

TextPart = Annotated[str, Field(min_length=1, max_length=8192)]


class NotePatch(ExportModel):
    source_snapshot_id: Identifier
    expected_note_hash: Digest
    start_byte: Annotated[int, Field(ge=0, le=2**63 - 1)]
    before: TextPart
    after: TextPart

    @model_validator(mode="after")
    def changed(self) -> Self:
        if self.before == self.after or not self.before.strip() or not self.after.strip():
            raise ValueError("A specific replacement is required")
        return self

    def digest(self):
        raw = json.dumps(
            self.model_dump(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return sha256(raw.encode()).hexdigest()


class ReviewExport(ExportModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    manifest_id: Annotated[str, Field(pattern=MANIFEST_ID_PATTERN)]
    vault_id: Identifier
    scope_id: Identifier
    issue_id: Identifier
    revision: Revision
    claims: Annotated[dict[Identifier, Digest], Field(min_length=1, max_length=64)]
    explanation: TextPart
    version_scope: TextPart
    evidence: Annotated[JsonArray[Evidence], Field(min_length=1, max_length=16)]
    patch: NotePatch

    @model_validator(mode="after")
    def content(self) -> Self:
        if not self.explanation.strip() or not self.version_scope.strip():
            raise ValueError("Explanation and version required")
        if len({e.evidence_id for e in self.evidence}) != len(self.evidence):
            raise ValueError("Duplicate evidence")
        return self


class Decision(ExportModel):
    expected_version: Revision
    action: Literal["APPROVE", "DEFER", "DISPUTE"]
    revision: Revision | None = None
    patch_hash: Digest | None = None
    expected_note_hash: Digest | None = None
    reason: Annotated[str, Field(min_length=1, max_length=800)] | None = None

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        approval = self.action == "APPROVE"
        for value in (self.revision, self.patch_hash, self.expected_note_hash):
            if (value is not None) != approval:
                raise ValueError("Approval requires the exact revision and both hashes")
        if (self.action == "DISPUTE") != (self.reason is not None):
            raise ValueError("Only disputes require a reason")
        if self.reason is not None and (not self.reason.strip() or "\x00" in self.reason):
            raise ValueError("Invalid reason")
        return self


def read_review_file(root, mapping, manifest_id, model, folder):
    if folder not in {"reviews", "results"}:
        raise KnowledgeImportError("INVALID_INPUT")
    directory = mapping.model_copy(update={"relative_dir": mapping.relative_dir + "/" + folder})
    try:
        raw, meta = read_manifest_files(root, scope=directory, manifest_id=manifest_id)
        metadata, data = decode_manifest(raw, meta, manifest_id)
        review = model.model_validate(data)
        if (review.manifest_id, review.vault_id, review.scope_id) != (
            manifest_id,
            mapping.vault_id,
            mapping.scope_id,
        ):
            raise ValueError("Scope mismatch")
        return review, metadata.manifest_sha256
    except ExportValidationError as error:
        raise KnowledgeImportError(error.code) from None
    except ValueError:
        raise KnowledgeImportError("EXPORT_INVALID") from None


def read_review(root, mapping, manifest_id):
    return read_review_file(root, mapping, manifest_id, ReviewExport, "reviews")


def review_scope(session, key):
    row = session.get(KnowledgeScope, key)
    if row is None:
        raise KnowledgeImportError("SCOPE_NOT_FOUND")
    if not row.enabled:
        raise KnowledgeImportError("SCOPE_DISABLED")
    if row.sync_state != "READY" or session.get(LearningControl, 1).recovery_required:
        raise KnowledgeImportError("REVIEW_SOURCE_CHANGED")
    return row


def verify_proposal(session, scope, review):
    # 과거에 차단을 관측한 이력으로 현재 제안을 승인하지 않습니다.
    source = session.get(KnowledgeSourceSnapshot, (scope.vault_id, review.patch.source_snapshot_id))
    if not source or source.data["source_content_hash"] != review.patch.expected_note_hash:
        raise KnowledgeImportError("REVIEW_SOURCE_CHANGED")
    versions = session.scalars(
        select(KnowledgeClaimVersion).where(
            KnowledgeClaimVersion.import_id == scope.current_import_id,
            KnowledgeClaimVersion.vault_id == scope.vault_id,
            KnowledgeClaimVersion.claim_id.in_(review.claims),
        )
    ).all()
    if len(versions) != len(review.claims) or any(
        v.content_hash != review.claims[v.claim_id]
        or review.issue_id not in v.data["blocking_issue_refs"]
        or review.patch.source_snapshot_id not in v.data["study"]["source_snapshot_ids"]
        for v in versions
    ):
        raise KnowledgeImportError("REVIEW_SOURCE_CHANGED")


def import_review(session, mapping: ExportScope, version, review, digest):
    lock_knowledge_state(session)
    scope = review_scope(session, mapping.scope_key)
    if scope.configuration_version != version:
        raise KnowledgeImportError("CONFIGURATION_CONFLICT")
    verify_proposal(session, scope, review)
    existing = session.scalar(
        select(ReviewProposal).where(ReviewProposal.manifest_id == review.manifest_id)
    )
    if existing:
        if existing.manifest_hash != digest:
            raise KnowledgeImportError("MANIFEST_CONFLICT")
        return existing, False
    issue = session.scalar(
        select(ReviewIssue).where(
            ReviewIssue.vault_id == scope.vault_id, ReviewIssue.issue_id == review.issue_id
        )
    )
    if issue is None:
        issue = ReviewIssue(
            id=uuid4(),
            scope_key=scope.scope_key,
            vault_id=scope.vault_id,
            issue_id=review.issue_id,
            revision=review.revision,
            version=1,
            status="OPEN",
        )
        session.add(issue)
    else:
        if issue.scope_key != scope.scope_key or issue.status == "APPROVED":
            raise KnowledgeImportError("REVIEW_CONFLICT")
        if review.revision <= issue.revision:
            raise KnowledgeImportError("REVISION_CONFLICT")
        issue.version += 1
        issue.revision = review.revision
        issue.status = "OPEN"
    session.flush()
    proposal = ReviewProposal(
        issue_id=issue.id,
        revision=review.revision,
        manifest_id=review.manifest_id,
        manifest_hash=digest,
        import_id=scope.current_import_id,
        patch_hash=review.patch.digest(),
        data=review.model_dump(mode="json"),
    )
    session.add(proposal)
    session.flush()
    return proposal, True


def decide(session, issue_id, body):
    lock_knowledge_state(session)
    issue = session.get(ReviewIssue, issue_id, with_for_update=True)
    if issue is None:
        raise KnowledgeImportError("REVIEW_NOT_FOUND")
    if (
        issue.version != body.expected_version
        or issue.status not in {"OPEN", "DEFERRED"}
        or (issue.status == "DEFERRED" and body.action == "DEFER")
    ):
        raise KnowledgeImportError("REVIEW_CONFLICT")
    scope = review_scope(session, issue.scope_key)
    approved = body.action == "APPROVE"
    if approved:
        proposal = session.get(ReviewProposal, (issue.id, issue.revision))
        review = ReviewExport.model_validate(proposal.data)
        if (
            body.revision != issue.revision
            or body.patch_hash != proposal.patch_hash
            or body.patch_hash != review.patch.digest()
            or body.expected_note_hash != review.patch.expected_note_hash
        ):
            raise KnowledgeImportError("REVIEW_CONFLICT")
        verify_proposal(session, scope, review)
    issue.version += 1
    issue.status = {"APPROVE": "APPROVED", "DEFER": "DEFERRED", "DISPUTE": "DISPUTED"}[body.action]
    row = ReviewDecision(
        issue_id=issue.id,
        version=issue.version,
        revision=issue.revision,
        action=body.action,
        reason=body.reason,
        request_id=uuid4() if approved else None,
        request_status="PENDING_EXECUTION" if approved else None,
    )
    session.add(row)
    session.flush()
    return issue, row
