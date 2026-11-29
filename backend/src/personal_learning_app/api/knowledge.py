import re
from datetime import UTC
from typing import Annotated, Self

from fastapi import APIRouter, Depends, Request
from pydantic import Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from personal_learning_app.api.auth import (
    COOKIE_NAME,
    ReadyDatabase,
    read_json,
    require_origin,
)
from personal_learning_app.auth import AuthError, require_admin_session, require_csrf
from personal_learning_app.knowledge import MAX_REVISION, ExportModel, ExportScope
from personal_learning_app.knowledge_imports import register_scope, update_scope
from personal_learning_app.knowledge_models import KnowledgeImport, KnowledgeScope


def reject_authorization(request: Request) -> None:
    if request.headers.getlist("authorization"):
        code = "AMBIGUOUS_AUTH" if COOKIE_NAME in request.cookies else "SCOPE_FORBIDDEN"
        raise AuthError(403, code, "관리자 세션으로 요청해 주세요.")


router = APIRouter(prefix="/api/v1/knowledge/scopes", dependencies=[Depends(reject_authorization)])


async def scope_body(request: Request) -> dict:
    try:
        return await read_json(request)
    except AuthError as error:
        if error.status == 413:
            raise AuthError(413, "INPUT_TOO_LARGE", "요청이 너무 큽니다.") from None
        raise


JsonBody = Annotated[dict, Depends(scope_body)]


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
        "head": None
        if head is None
        else {
            "import_id": str(head.id),
            "manifest_id": head.manifest_id,
            "export_revision": head.export_revision,
            "manifest_sha256": head.manifest_sha256,
            "applied_at": head.applied_at.astimezone(UTC).isoformat(),
        },
    }


@router.get("")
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


@router.post("", status_code=201, dependencies=[Depends(require_origin)])
def create_scope(request: Request, database: ReadyDatabase, body: JsonBody) -> dict:
    data = _input(ScopeRegistration, body)
    mapping = ExportScope.model_validate(data.model_dump(exclude={"enabled"}))
    with Session(database.engine) as session, session.begin():
        _admin(request, session, write=True)
        scope = register_scope(session, mapping, enabled=data.enabled)
        result = _payload(scope, None)
        _admin(request, session, write=True)
    return result


@router.patch("/{scope_key}", dependencies=[Depends(require_origin)])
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
