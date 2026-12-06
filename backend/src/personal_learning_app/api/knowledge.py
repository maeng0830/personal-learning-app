import logging
import re
from datetime import UTC
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field, ValidationError, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from personal_learning_app.api.auth import (
    COOKIE_NAME,
    ReadyDatabase,
    read_json,
    ready_database,
    require_origin,
)
from personal_learning_app.auth import AuthError, require_admin_session, require_csrf
from personal_learning_app.import_auth import require_import_token
from personal_learning_app.knowledge import (
    MANIFEST_ID_PATTERN,
    MAX_REVISION,
    ExportModel,
    ExportScope,
    ExportValidationError,
    Identifier,
    Objective,
)
from personal_learning_app.knowledge_eligibility import claim_eligibility
from personal_learning_app.knowledge_files import load_export
from personal_learning_app.knowledge_imports import (
    ImportTicket,
    KnowledgeImportError,
    fail_import,
    finish_import,
    register_scope,
    start_import,
    update_scope,
)
from personal_learning_app.knowledge_models import KnowledgeImport, KnowledgeScope
from personal_learning_app.learning_models import LearningControl

logger = logging.getLogger(__name__)
IMPORTS_PATH = "/imports"


def knowledge_auth_boundary(request: Request) -> None:
    headers = request.headers.getlist("authorization")
    if not headers:
        return
    if request.headers.getlist("cookie"):
        raise AuthError(403, "AMBIGUOUS_AUTH", "인증 방식을 하나만 사용해 주세요.")
    if request.method != "POST" or request.scope["route"].path != router.prefix + IMPORTS_PATH:
        raise AuthError(403, "SCOPE_FORBIDDEN", "관리자 세션으로 요청해 주세요.")
    if request.headers.getlist("origin"):
        raise AuthError(403, "ORIGIN_REJECTED", "허용되지 않은 요청입니다.")
    if len(headers) != 1 or headers[0].partition(" ")[0].lower() != "bearer":
        raise AuthError(401, "AUTH_REQUIRED", "유효한 import 토큰이 필요합니다.")


def import_origin(request: Request) -> None:
    if not request.headers.getlist("authorization"):
        require_origin(request)


router = APIRouter(prefix="/api/v1/knowledge", dependencies=[Depends(knowledge_auth_boundary)])


async def knowledge_body(request: Request) -> dict:
    try:
        return await read_json(request)
    except AuthError as error:
        if error.status == 413:
            raise AuthError(413, "INPUT_TOO_LARGE", "요청이 너무 큽니다.") from None
        raise


JsonBody = Annotated[dict, Depends(knowledge_body)]


class ScopeRegistration(ExportScope):
    enabled: bool = True


class ScopeUpdate(ExportModel):
    expected_configuration_version: Annotated[int, Field(ge=1, le=MAX_REVISION)]
    enabled: bool | None = None
    relative_dir: str | None = None

    @model_validator(mode="after")
    def changes(self) -> Self:
        fields = self.model_fields_set - {"expected_configuration_version"}
        if not fields or any(getattr(self, field) is None for field in fields):
            raise ValueError("A non-null configuration change is required")
        return self


class ImportRequest(ExportModel):
    manifest_id: Annotated[str, Field(pattern=MANIFEST_ID_PATTERN)]


class EligibilityRequest(ExportModel):
    scope_key: Annotated[str, Field(pattern=r"\A[a-z][a-z0-9_]{0,31}\z")]
    claim_id: Identifier
    objective: Objective


def _admin(request: Request, session: Session, *, write: bool = False) -> None:
    try:
        row = require_admin_session(session, request.cookies.get(COOKIE_NAME))
    except AuthError as error:
        if error.status == 401:
            raise AuthError(401, "AUTH_REQUIRED", "다시 로그인해 주세요.") from None
        raise
    if write:
        tokens = request.headers.getlist("x-csrf-token")
        require_csrf(row, tokens[0] if len(tokens) == 1 else None)


def _input(model, body):
    try:
        return model.model_validate(body)
    except ValidationError:
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.") from None


def _import_auth(request: Request, session: Session, manifest_id: str) -> None:
    authorization = request.headers.getlist("authorization")
    if authorization:
        token = authorization[0].partition(" ")[2].lstrip(" ")
        require_import_token(session, token, manifest_id.split("-", 1)[0])
    else:
        _admin(request, session, write=True)


def _head_payload(head: KnowledgeImport | None) -> dict | None:
    if head is None:
        return None
    return {
        "import_id": str(head.id),
        "manifest_id": head.manifest_id,
        "export_revision": head.export_revision,
        "manifest_sha256": head.manifest_sha256,
        "applied_at": head.applied_at.astimezone(UTC).isoformat(),
    }


def _payload(scope: KnowledgeScope, head: KnowledgeImport | None) -> dict:
    return {
        "scope_key": scope.scope_key,
        "vault_id": scope.vault_id,
        "scope_id": scope.scope_id,
        "relative_dir": scope.relative_dir,
        "enabled": scope.enabled,
        "configuration_version": scope.configuration_version,
        "sync_state": scope.sync_state,
        "requires_new_revision": scope.requires_new_revision,
        "last_error_code": scope.last_error_code,
        "head": _head_payload(head),
    }


@router.get("/scopes")
def list_scopes(request: Request, database: ReadyDatabase) -> dict:
    with Session(database.engine) as session, session.begin():
        _admin(request, session)
        rows = session.execute(
            select(KnowledgeScope, KnowledgeImport)
            .outerjoin(KnowledgeImport, KnowledgeScope.current_import_id == KnowledgeImport.id)
            .order_by(KnowledgeScope.scope_key)
        ).all()
        result = {"scopes": [_payload(scope, head) for scope, head in rows]}
    return result


@router.post("/scopes", status_code=201, dependencies=[Depends(require_origin)])
def create_scope(request: Request, database: ReadyDatabase, body: JsonBody) -> dict:
    data = _input(ScopeRegistration, body)
    mapping = ExportScope.model_validate(data.model_dump(exclude={"enabled"}))
    with Session(database.engine) as session, session.begin():
        _admin(request, session, write=True)
        scope = register_scope(session, mapping, enabled=data.enabled)
        result = _payload(scope, None)
        _admin(request, session, write=True)
    return result


@router.patch("/scopes/{scope_key}", dependencies=[Depends(require_origin)])
def change_scope(scope_key: str, request: Request, database: ReadyDatabase, body: JsonBody) -> dict:
    if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", scope_key) is None:
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.")
    data = _input(ScopeUpdate, body)
    with Session(database.engine) as session, session.begin():
        _admin(request, session, write=True)
        scope = update_scope(session, scope_key, **data.model_dump())
        head = (
            session.get(KnowledgeImport, scope.current_import_id)
            if scope.current_import_id
            else None
        )
        result = _payload(scope, head)
        _admin(request, session, write=True)
    return result


@router.get("/scopes/{scope_key}/claims/{claim_id}/eligibility")
def get_claim_eligibility(
    scope_key: str,
    claim_id: str,
    request: Request,
    database: ReadyDatabase,
    objective: str | None = None,
) -> dict:
    if (
        set(request.query_params) != {"objective"}
        or len(request.query_params.getlist("objective")) != 1
    ):
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.")
    data = _input(
        EligibilityRequest,
        {"scope_key": scope_key, "claim_id": claim_id, "objective": objective},
    )
    with Session(database.engine) as session, session.begin():
        _admin(request, session)
        result = claim_eligibility(session, **data.model_dump())
    return result


def _import_payload(
    session: Session, imported: KnowledgeImport, scope: KnowledgeScope, head: KnowledgeImport | None
) -> dict:
    control = session.get(LearningControl, 1, populate_existing=True)
    return {
        "import_id": str(imported.id),
        "outcome": "APPLIED",
        "scope_key": scope.scope_key,
        "vault_id": imported.vault_id,
        "scope_id": scope.scope_id,
        "manifest_id": imported.manifest_id,
        "manifest_sha256": imported.manifest_sha256,
        "size_bytes": imported.size_bytes,
        "export_revision": imported.export_revision,
        "schema_version": imported.schema_version,
        "adapter_version": imported.adapter_version,
        "generated_at": imported.generated_at.astimezone(UTC).isoformat(),
        "applied_at": imported.applied_at.astimezone(UTC).isoformat(),
        "head": _head_payload(head),
        "sync_state": scope.sync_state,
        "requires_new_revision": scope.requires_new_revision,
        "changes": imported.changes,
        "follow_up_status": (
            "LEARNING_REPLAY_PENDING"
            if control.projection_rebuild_required
            or control.source_version != control.published_source_version
            else "NOT_REQUIRED"
        ),
    }


def _record_failure(
    request: Request, database: ReadyDatabase, ticket: ImportTicket, code: str
) -> None:
    try:
        ready_database(request)
        with Session(database.engine) as session, session.begin():
            fail_import(session, ticket, code)
    except AuthError, SQLAlchemyError:
        raise
    except Exception:
        logger.error(
            "knowledge_import_failure_unavailable",
            exc_info=True,
            extra={"request_id": request.state.request_id, "error_code": "IMPORT_UNAVAILABLE"},
        )
        raise KnowledgeImportError("IMPORT_UNAVAILABLE") from None


@router.post(IMPORTS_PATH, dependencies=[Depends(import_origin)])
def create_import(
    request: Request, response: Response, database: ReadyDatabase, body: JsonBody
) -> dict:
    data = _input(ImportRequest, body)
    with Session(database.engine) as session, session.begin():
        _import_auth(request, session, data.manifest_id)
        ticket = start_import(session, data.manifest_id)
        _import_auth(request, session, data.manifest_id)
    try:
        # DB 연결과 인증 잠금을 반환한 뒤 등록된 export만 읽습니다.
        validated = load_export(
            request.app.state.settings.knowledge_export_dir,
            scope=ticket.scope,
            manifest_id=ticket.manifest_id,
            now=ticket.started_at,
        )
        ready_database(request)
        with Session(database.engine) as session, session.begin():
            _import_auth(request, session, data.manifest_id)
            result = finish_import(session, ticket, validated)
            imported = session.get(KnowledgeImport, result.import_id)
            scope = session.get(KnowledgeScope, ticket.scope.scope_key)
            head = session.get(KnowledgeImport, result.head_import_id)
            payload = _import_payload(session, imported, scope, head)
            payload.update(outcome=result.outcome, changes=result.changes)
            _import_auth(request, session, data.manifest_id)
            if ticket.expires_at <= session.scalar(select(func.clock_timestamp())):
                raise KnowledgeImportError("IMPORT_REPLACED")
    except AuthError:
        # 인증·준비 검사 실패로 새 상태를 쓰지 않습니다. 먼저 commit한 동기화 의도는 남습니다.
        raise
    except (ExportValidationError, KnowledgeImportError) as error:
        _record_failure(request, database, ticket, error.code)
        raise KnowledgeImportError(error.code) from None
    except SQLAlchemyError:
        _record_failure(request, database, ticket, "DATABASE_UNAVAILABLE")
        raise
    except Exception:
        logger.error(
            "knowledge_import_unavailable",
            exc_info=True,
            extra={"request_id": request.state.request_id, "error_code": "IMPORT_UNAVAILABLE"},
        )
        _record_failure(request, database, ticket, "IMPORT_UNAVAILABLE")
        raise KnowledgeImportError("IMPORT_UNAVAILABLE") from None
    response.status_code = 201 if result.outcome == "APPLIED" else 200
    return payload


@router.get("/imports/{import_id}")
def get_import(import_id: str, request: Request, database: ReadyDatabase) -> dict:
    try:
        identifier = UUID(import_id)
    except ValueError:
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.") from None
    with Session(database.engine) as session, session.begin():
        _admin(request, session)
        imported = session.get(KnowledgeImport, identifier)
        if imported is None:
            raise KnowledgeImportError("IMPORT_NOT_FOUND")
        scope = session.get(KnowledgeScope, imported.scope_key)
        head = (
            session.get(KnowledgeImport, scope.current_import_id)
            if scope.current_import_id
            else None
        )
        payload = _import_payload(session, imported, scope, head)
    return payload
