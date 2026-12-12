"""관리자 검토함입니다. 외부 실행이나 지식 차단 해제를 수행하지 않습니다."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from personal_learning_app.api.auth import (
    ReadyDatabase,
    ready_database,
    require_api_admin,
    require_origin,
)
from personal_learning_app.api.knowledge import (
    ImportRequest,
    JsonBody,
    _input,
    knowledge_auth_boundary,
)
from personal_learning_app.knowledge import ExportScope
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import ReviewDecision, ReviewIssue, ReviewProposal
from personal_learning_app.review import Decision, decide, import_review, read_review, review_scope

router = APIRouter(prefix="/api/v1/knowledge", dependencies=[Depends(knowledge_auth_boundary)])


@router.post("/review-imports", dependencies=[Depends(require_origin)])
def create_review(
    request: Request, response: Response, database: ReadyDatabase, body: JsonBody
) -> dict:
    manifest_id = _input(ImportRequest, body).manifest_id
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        scope = review_scope(session, manifest_id.split("-", 1)[0])
        mapping = ExportScope.model_validate(scope, from_attributes=True)
        version = scope.configuration_version
    review, digest = read_review(
        request.app.state.settings.knowledge_export_dir, mapping, manifest_id
    )
    ready_database(request)
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        proposal, created = import_review(session, mapping, version, review, digest)
        response.status_code = 201 if created else 200
        require_api_admin(request, session, write=True)
        return {"id": str(proposal.issue_id), "revision": proposal.revision}


def _summary(issue):
    return {
        "id": str(issue.id),
        "issue_id": issue.issue_id,
        "scope_key": issue.scope_key,
        "version": issue.version,
        "revision": issue.revision,
        "status": issue.status,
    }


def _decision(row):
    return {
        "version": row.version,
        "action": row.action,
        "revision": row.revision,
        "reason": row.reason,
        "decided_at": row.decided_at.isoformat(),
        "request_id": str(row.request_id) if row.request_id else None,
        "request_status": row.request_status,
    }


@router.get("/issues")
def list_issues(request: Request, database: ReadyDatabase, status: str | None = None) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session)
        query = select(ReviewIssue).order_by(ReviewIssue.scope_key, ReviewIssue.issue_id)
        if status is not None:
            if status not in {"OPEN", "DEFERRED", "DISPUTED", "APPROVED", "CONFLICT", "RESOLVED"}:
                raise KnowledgeImportError("INVALID_INPUT")
            query = query.where(ReviewIssue.status == status)
        return {"issues": [_summary(issue) for issue in session.scalars(query)]}


@router.get("/issues/{issue_id}")
def get_issue(issue_id: UUID, request: Request, database: ReadyDatabase) -> dict:
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        issue = session.get(ReviewIssue, issue_id)
        if issue is None:
            raise KnowledgeImportError("REVIEW_NOT_FOUND")
        proposal = session.get(ReviewProposal, (issue.id, issue.revision))
        history = session.scalars(
            select(ReviewDecision)
            .where(ReviewDecision.issue_id == issue_id)
            .order_by(ReviewDecision.version)
        )
        return _summary(issue) | {
            "proposal": proposal.data,
            "patch_hash": proposal.patch_hash,
            "decisions": [_decision(d) for d in history],
        }


@router.post("/issues/{issue_id}/decisions", dependencies=[Depends(require_origin)])
def record_decision(
    issue_id: UUID, request: Request, database: ReadyDatabase, body: JsonBody
) -> dict:
    data = _input(Decision, body)
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        issue, row = decide(session, issue_id, data)
        require_api_admin(request, session, write=True)
        return _summary(issue) | {"decision": _decision(row)}


@router.get("/corrections/{request_id}")
def correction(request_id: UUID, request: Request, database: ReadyDatabase) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session)
        row = session.scalar(select(ReviewDecision).where(ReviewDecision.request_id == request_id))
        if row is None:
            raise KnowledgeImportError("REVIEW_NOT_FOUND")
        proposal = session.get(ReviewProposal, (row.issue_id, row.revision))
        return _decision(row) | {
            "id": str(row.issue_id),
            "issue_id": proposal.data["issue_id"],
            "patch_hash": proposal.patch_hash,
            "patch": proposal.data["patch"],
        }
