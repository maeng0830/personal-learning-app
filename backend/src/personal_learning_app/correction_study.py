"""정정 결과와 사용자가 확인한 최신 지식 버전을 분리합니다."""

from uuid import UUID

from sqlalchemy import select

from personal_learning_app.knowledge import Digest, ExportModel, Revision
from personal_learning_app.knowledge_eligibility import claim_eligibility, lock_knowledge_state
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    CorrectionResult,
    CorrectionStudyApproval,
    KnowledgeBlock,
    KnowledgeClaimVersion,
    KnowledgeImport,
    ReviewDecision,
    ReviewIssue,
)
from personal_learning_app.review import review_scope


class StudyDecision(ExportModel):
    expected_version: Revision
    import_id: str
    content_hash: Digest
    confirmed: bool


def _content(version):
    return {
        "content_hash": version.content_hash,
        "statement": version.data["statement"],
        "concept_id": version.concept_id,
        "qualifiers": version.data["qualifiers"],
    }


def review_study(session, issue_id: UUID, claim_id: str, decision: StudyDecision | None = None):
    if decision is not None:
        lock_knowledge_state(session)
    issue = session.get(ReviewIssue, issue_id, with_for_update=decision is not None)
    if issue is None:
        raise KnowledgeImportError("REVIEW_NOT_FOUND")
    if issue.status != "RESOLVED":
        raise KnowledgeImportError("REVIEW_CONFLICT")
    scope = review_scope(session, issue.scope_key)
    vault = scope.vault_id
    result = session.scalar(
        select(CorrectionResult)
        .join(ReviewDecision, ReviewDecision.request_id == CorrectionResult.request_id)
        .where(
            ReviewDecision.issue_id == issue.id,
            ReviewDecision.revision == issue.revision,
            ReviewDecision.request_status == "COMPLETED",
            CorrectionResult.confirmed_import_id.is_not(None),
        )
    )
    if not result or claim_id not in result.data["applied"]["claims"]:
        raise KnowledgeImportError("REVIEW_NOT_FOUND")
    block = session.get(KnowledgeBlock, (vault, claim_id, issue.issue_id), populate_existing=True)
    confirmed = session.get(KnowledgeImport, result.confirmed_import_id)
    original = session.get(KnowledgeClaimVersion, (confirmed.id, vault, claim_id))
    head_id = scope.current_import_id
    current = session.get(KnowledgeClaimVersion, (head_id, vault, claim_id))
    if not block or not current:
        raise KnowledgeImportError("REVIEW_SOURCE_CHANGED")

    # 같은 이슈가 다시 등장했다가 FULL에서 빠져도 과거 해결 결과로 승인하지 않습니다.
    reopened = session.scalar(
        select(KnowledgeImport.id)
        .join(KnowledgeClaimVersion, KnowledgeImport.id == KnowledgeClaimVersion.import_id)
        .where(
            KnowledgeImport.scope_key == scope.scope_key,
            KnowledgeImport.export_revision > confirmed.export_revision,
            KnowledgeClaimVersion.vault_id == vault,
            KnowledgeClaimVersion.claim_id == claim_id,
            KnowledgeClaimVersion.data["blocking_issue_refs"].contains([issue.issue_id]),
        )
        .limit(1)
    )
    # 학습 승인으로 해소할 수 있는 두 조건만 분리합니다. 출제할 때는 목표도 다시 검사합니다.
    gate = claim_eligibility(session, scope_key=scope.scope_key, claim_id=claim_id, objective=None)
    reasons = [r for r in gate["reasons"] if r not in {"APPROVAL_REQUIRED", "BLOCKING_ISSUE"}]
    if reopened or current.data["blocking_issue_refs"]:
        reasons.append("BLOCKING_ISSUE")
    if decision is not None:
        if (
            not decision.confirmed
            or issue.version != decision.expected_version
            or str(head_id) != decision.import_id
            or current.content_hash != decision.content_hash
        ):
            raise KnowledgeImportError("REVIEW_CONFLICT")
        if reasons:
            raise KnowledgeImportError("REVIEW_SOURCE_CHANGED")
        if block.study_import_id is None:
            session.add(
                CorrectionStudyApproval(
                    vault_id=vault,
                    claim_id=claim_id,
                    issue_id=issue.issue_id,
                    request_id=result.request_id,
                    import_id=head_id,
                    content_hash=current.content_hash,
                )
            )
            session.flush()
            block.study_import_id = head_id
            session.flush()
        return {"approved": True}

    return {
        "issue_version": issue.version,
        "claim_id": claim_id,
        "import_id": str(head_id),
        "confirmed": _content(original),
        "current": _content(current),
        "evidence": current.data["verification"]["evidence"],
        "approved": block.study_import_id is not None,
        "reasons": reasons,
        "other_blocks": session.scalar(
            select(KnowledgeBlock.issue_id)
            .where(
                KnowledgeBlock.vault_id == vault,
                KnowledgeBlock.claim_id == claim_id,
                KnowledgeBlock.issue_id != issue.issue_id,
                KnowledgeBlock.study_import_id.is_(None),
            )
            .limit(1)
        )
        is not None,
    }
