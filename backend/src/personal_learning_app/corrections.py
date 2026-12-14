"""승인된 범위만 전달하고 외부 결과를 해당 FULL과 대조합니다."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from personal_learning_app.knowledge import (
    MANIFEST_ID_PATTERN,
    Claim,
    Digest,
    ExportModel,
    ExportScope,
    Identifier,
    Revision,
)
from personal_learning_app.knowledge_eligibility import lock_knowledge_state
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    CorrectionResult,
    KnowledgeClaimVersion,
    KnowledgeImport,
    KnowledgeSourceSnapshot,
    ReviewDecision,
    ReviewIssue,
    ReviewProposal,
)
from personal_learning_app.review import (
    ReviewExport,
    read_review_file,
    review_scope,
    verify_proposal,
)

ManifestId = Annotated[str, Field(pattern=MANIFEST_ID_PATTERN)]


class Applied(ExportModel):
    full_id: ManifestId
    full_hash: Digest
    source_snapshot_id: Identifier
    note_hash: Digest
    claims: Annotated[dict[Identifier, Digest], Field(min_length=1, max_length=64)]


class Result(ExportModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    manifest_id: ManifestId
    vault_id: Identifier
    scope_id: Identifier
    request_id: Annotated[str, Field(max_length=36)]
    sequence: Revision
    patch_hash: Digest
    observed_note_hash: Digest
    status: Literal["APPLYING", "FAILED_CONFLICT", "FAILED_RETRYABLE", "APPLIED"]
    applied: Applied | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if str(UUID(self.request_id)) != self.request_id:
            raise ValueError("Canonical request ID required")
        if (self.status == "APPLIED") != (self.applied is not None):
            raise ValueError("Only applied patches require a new snapshot")
        if self.applied and self.applied.note_hash == self.observed_note_hash:
            raise ValueError("Unchanged note")
        return self


def _requests(scope_key):
    return (
        select(ReviewDecision, ReviewIssue, ReviewProposal)
        .join(ReviewIssue, ReviewIssue.id == ReviewDecision.issue_id)
        .join(
            ReviewProposal,
            and_(
                ReviewProposal.issue_id == ReviewDecision.issue_id,
                ReviewProposal.revision == ReviewDecision.revision,
            ),
        )
        .where(ReviewIssue.scope_key == scope_key, ReviewDecision.action == "APPROVE")
    )


def export_requests(engine, scope_key):
    # 내보내기는 실행자가 접수했다는 보장이 없으므로 상태를 바꾸지 않습니다.
    with Session(engine) as session, session.begin():
        lock_knowledge_state(session)
        scope = review_scope(session, scope_key)
        query = (
            _requests(scope_key)
            .where(ReviewDecision.request_status.in_(("PENDING_EXECUTION", "FAILED_RETRYABLE")))
            .order_by(ReviewDecision.decided_at, ReviewDecision.request_id)
        )
        requests = []
        blocked = []
        for row, issue, proposal in session.execute(query):
            review = ReviewExport.model_validate(proposal.data)
            try:
                verify_proposal(session, scope, review)
            except KnowledgeImportError as error:
                if error.code != "REVIEW_SOURCE_CHANGED":
                    raise
                blocked.append(str(row.request_id))
                continue
            if review.patch.digest() != proposal.patch_hash:
                raise KnowledgeImportError("REVIEW_CONFLICT")
            source = session.get(
                KnowledgeSourceSnapshot, (scope.vault_id, review.patch.source_snapshot_id)
            )
            requests.append(
                dict(
                    request_id=str(row.request_id),
                    issue_id=issue.issue_id,
                    revision=row.revision,
                    source_id=source.data["source_id"],
                    patch_hash=proposal.patch_hash,
                    patch=proposal.data["patch"],
                    claims=review.claims,
                )
            )
        return dict(
            schema_version=1,
            vault_id=scope.vault_id,
            scope_id=scope.scope_id,
            requests=requests,
            blocked_request_ids=blocked,
        )


def _latest(session, request_id):
    return session.scalar(
        select(CorrectionResult)
        .where(CorrectionResult.request_id == request_id)
        .order_by(CorrectionResult.sequence.desc())
        .limit(1)
    )


def _confirmed(session, head, proposal, applied, approved_at):
    if head.manifest_id != applied.full_id or head.manifest_sha256 != applied.full_hash:
        return False
    old = session.get(KnowledgeImport, proposal.import_id)
    if head.export_revision <= old.export_revision or head.applied_at < approved_at:
        return False
    vault = head.vault_id
    original = session.get(
        KnowledgeSourceSnapshot, (vault, proposal.data["patch"]["source_snapshot_id"])
    )
    source = session.get(KnowledgeSourceSnapshot, (vault, applied.source_snapshot_id))
    if (
        not source
        or source.data["source_id"] != original.data["source_id"]
        or source.data["source_revision"] <= original.data["source_revision"]
        or source.data["source_content_hash"] != applied.note_hash
    ):
        return False
    now = session.scalar(select(func.clock_timestamp()))
    for key, digest in applied.claims.items():
        version = session.get(KnowledgeClaimVersion, (head.id, vault, key))
        if not version or version.content_hash != digest:
            return False
        claim = Claim.model_validate(version.data)
        previous = session.get(KnowledgeClaimVersion, (old.id, vault, key))
        check = claim.verification
        if (
            not claim.active
            or claim.blocking_issue_refs
            or applied.source_snapshot_id not in claim.study.source_snapshot_ids
            or check.status != "VERIFIED"
            or check.revision <= previous.verification_revision
            or (check.valid_until is not None and check.valid_until <= now)
        ):
            return False
    return True


def _confirm(session, scope, row, issue, proposal, event):
    applied = Applied.model_validate(event.data["applied"])
    head = session.get(KnowledgeImport, scope.current_import_id)
    if _confirmed(session, head, proposal, applied, row.decided_at):
        event.confirmed_import_id = head.id
        row.request_status = "COMPLETED"
        issue.status = "RESOLVED"
        issue.version += 1
        # 차단 이력과 학습 편입 결정은 여기서 변경하지 않습니다.


def confirm_synced(session, scope):
    # 지식 import가 이미 Vault와 scope를 잠근 상태에서만 호출합니다.
    query = _requests(scope.scope_key).where(ReviewDecision.request_status == "SYNCING")
    for row, issue, proposal in session.execute(query):
        _confirm(session, scope, row, issue, proposal, _latest(session, row.request_id))


def _accept(session, scope, result, digest):
    key = UUID(result.request_id)
    request = session.execute(
        _requests(scope.scope_key).where(ReviewDecision.request_id == key)
    ).one_or_none()
    if request is None:
        raise KnowledgeImportError("REVIEW_NOT_FOUND")
    row, issue, proposal = request
    if result.patch_hash != proposal.patch_hash:
        raise KnowledgeImportError("REVIEW_CONFLICT")
    existing = session.scalar(
        select(CorrectionResult).where(CorrectionResult.manifest_id == result.manifest_id)
    )
    if existing:
        if existing.manifest_hash != digest:
            raise KnowledgeImportError("MANIFEST_CONFLICT")
        return row.request_status
    previous = _latest(session, key)
    if previous and result.sequence <= previous.sequence:
        raise KnowledgeImportError("REVISION_CONFLICT")
    if row.request_status in {"COMPLETED", "FAILED_CONFLICT"} or issue.revision != row.revision:
        raise KnowledgeImportError("REVIEW_CONFLICT")
    if row.request_status == "SYNCING":
        # 재검증이 끝난 새 FULL 증빙만 허용하고 적용 전 상태로 되돌리지 않습니다.
        if not result.applied or result.applied.note_hash != previous.data["applied"]["note_hash"]:
            raise KnowledgeImportError("REVIEW_CONFLICT")
    mismatch = result.observed_note_hash != proposal.data["patch"]["expected_note_hash"]
    if mismatch != (result.status == "FAILED_CONFLICT"):
        raise KnowledgeImportError("REVIEW_CONFLICT")
    if result.applied and result.applied.claims.keys() != proposal.data["claims"].keys():
        raise KnowledgeImportError("REVIEW_CONFLICT")
    event = CorrectionResult(
        request_id=key,
        sequence=result.sequence,
        manifest_id=result.manifest_id,
        manifest_hash=digest,
        data=result.model_dump(mode="json"),
    )
    session.add(event)
    issue.version += 1
    if result.applied:
        row.request_status = "SYNCING"
        _confirm(session, scope, row, issue, proposal, event)
    else:
        row.request_status = result.status
        if mismatch:
            issue.status = "CONFLICT"
    return row.request_status


def receive_result(engine, root, manifest_id, *, authorize=None, check_ready=None):
    key = manifest_id.split("-", 1)[0]
    with Session(engine) as session, session.begin():
        if authorize:
            authorize(session)
        scope = review_scope(session, key)
        mapping = ExportScope.model_validate(scope, from_attributes=True)
        version = scope.configuration_version
    result, digest = read_review_file(root, mapping, manifest_id, Result, "results")
    if result.applied and result.applied.full_id.split("-", 1)[0] != key:
        raise KnowledgeImportError("EXPORT_INVALID")
    if check_ready:
        check_ready()
    with Session(engine) as session, session.begin():
        if authorize:
            authorize(session)
        lock_knowledge_state(session)
        scope = review_scope(session, key)
        if scope.configuration_version != version:
            raise KnowledgeImportError("CONFIGURATION_CONFLICT")
        status = _accept(session, scope, result, digest)
        if authorize:
            authorize(session)
        return {"request_id": result.request_id, "status": status}
