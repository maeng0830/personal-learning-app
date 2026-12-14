"""관리자 검토함입니다. 외부 실행이나 지식 차단 해제를 수행하지 않습니다."""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import and_, func, select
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
from personal_learning_app.correction_study import StudyDecision, review_study
from personal_learning_app.corrections import Result, receive_result
from personal_learning_app.knowledge import ExportScope, ExportValidationError, Identifier
from personal_learning_app.knowledge_files import latest_manifest_id, load_export
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.knowledge_models import (
    KnowledgeScope,
    KnowledgeSourceSnapshot,
    ReviewDecision,
    ReviewIssue,
    ReviewProposal,
)
from personal_learning_app.learning_models import QuizItemClaim
from personal_learning_app.review import (
    Decision,
    ReviewExport,
    decide,
    import_review,
    read_review,
    read_review_file,
    review_scope,
)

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
        query = (
            select(
                ReviewIssue,
                func.left(ReviewProposal.data["explanation"].astext, 120),
                ReviewDecision.request_status,
            )
            .join(
                ReviewProposal,
                and_(
                    ReviewProposal.issue_id == ReviewIssue.id,
                    ReviewProposal.revision == ReviewIssue.revision,
                ),
            )
            .outerjoin(
                ReviewDecision,
                and_(
                    ReviewDecision.issue_id == ReviewIssue.id,
                    ReviewDecision.revision == ReviewIssue.revision,
                    ReviewDecision.action == "APPROVE",
                ),
            )
            .order_by(ReviewIssue.scope_key, ReviewIssue.issue_id)
        )
        if status is not None:
            if status not in {"OPEN", "DEFERRED", "DISPUTED", "APPROVED", "CONFLICT", "RESOLVED"}:
                raise KnowledgeImportError("INVALID_INPUT")
            query = query.where(ReviewIssue.status == status)
        return {
            "issues": [
                _summary(issue) | {"preview": preview, "request_status": request_status}
                for issue, preview, request_status in session.execute(query)
            ]
        }


@router.get("/issues/{issue_id}")
def get_issue(issue_id: UUID, request: Request, database: ReadyDatabase) -> dict:
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        issue = session.get(ReviewIssue, issue_id)
        if issue is None:
            raise KnowledgeImportError("REVIEW_NOT_FOUND")
        proposal = session.get(ReviewProposal, (issue.id, issue.revision))
        source = session.get(
            KnowledgeSourceSnapshot, (issue.vault_id, proposal.data["patch"]["source_snapshot_id"])
        )
        related = session.scalar(
            select(func.count(QuizItemClaim.item_id.distinct())).where(
                QuizItemClaim.vault_id == issue.vault_id,
                QuizItemClaim.claim_id.in_(proposal.data["claims"].keys()),
            )
        )
        history = session.scalars(
            select(ReviewDecision)
            .where(ReviewDecision.issue_id == issue_id)
            .order_by(ReviewDecision.version)
        )
        return _summary(issue) | {
            "source_id": source.data["source_id"],
            "related_item_count": related,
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


@router.get("/issues/{issue_id}/study/{claim_id}")
def study_detail(
    issue_id: UUID, claim_id: Identifier, request: Request, database: ReadyDatabase
) -> dict:
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        return review_study(session, issue_id, claim_id)


@router.post("/issues/{issue_id}/study/{claim_id}", dependencies=[Depends(require_origin)])
def approve_study(
    issue_id: UUID, claim_id: Identifier, request: Request, database: ReadyDatabase, body: JsonBody
) -> dict:
    data = _input(StudyDecision, body)
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        result = review_study(session, issue_id, claim_id, data)
        require_api_admin(request, session, write=True)
        return result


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


@router.post("/correction-results", dependencies=[Depends(require_origin)])
def receive_correction(request: Request, database: ReadyDatabase, body: JsonBody) -> dict:
    manifest_id = _input(ImportRequest, body).manifest_id

    def authorize(session):
        require_api_admin(request, session, write=True)

    return receive_result(
        database.engine,
        request.app.state.settings.knowledge_export_dir,
        manifest_id,
        authorize=authorize,
        check_ready=lambda: ready_database(request),
    )


def _candidate(root, mapping, folder, model):
    directory = (
        mapping.model_copy(update={"relative_dir": mapping.relative_dir + "/" + folder})
        if folder
        else mapping
    )
    try:
        name = latest_manifest_id(root, directory)
    except ExportValidationError as error:
        return {"error": error.code} if error.code != "MANIFEST_NOT_FOUND" else None
    if not name:
        return None
    try:
        if folder:
            read_review_file(root, mapping, name, model, folder)
        else:
            load_export(root, scope=mapping, manifest_id=name, now=datetime.now(UTC))
    except (ExportValidationError, KnowledgeImportError) as error:
        return {"error": error.code}
    return {"manifest_id": name}


@router.get("/scopes/{scope_key}/candidates")
def candidates(scope_key: str, request: Request, database: ReadyDatabase) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session)
        scope = session.get(KnowledgeScope, scope_key)
        if not scope:
            raise KnowledgeImportError("SCOPE_NOT_FOUND")
        if not scope.enabled:
            raise KnowledgeImportError("SCOPE_DISABLED")
        mapping = ExportScope.model_validate(scope, from_attributes=True)
        version = scope.configuration_version

    root = request.app.state.settings.knowledge_export_dir
    result = {
        "imports": _candidate(root, mapping, "", None),
        "review-imports": _candidate(root, mapping, "reviews", ReviewExport),
        "correction-results": _candidate(root, mapping, "results", Result),
    }
    ready_database(request)
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session)
        current = session.get(KnowledgeScope, scope_key)
        if not current or current.configuration_version != version:
            raise KnowledgeImportError("CONFIGURATION_CONFLICT")
    return {"configuration_version": version, "candidates": result}
