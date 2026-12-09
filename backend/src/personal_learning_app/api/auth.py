import json
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from personal_learning_app.auth import (
    SESSION_MAX_AGE,
    AuthError,
    PasswordValidationError,
    login,
    logout,
    require_admin_session,
    require_csrf,
    session_status,
    validate_password,
)
from personal_learning_app.db import Database

router = APIRouter(prefix="/api/v1/auth")
COOKIE_NAME = "pla_session"
MAX_BODY_BYTES = 4096


def require_session_auth(request: Request) -> None:
    if request.headers.getlist("authorization"):
        raise AuthError(403, "SCOPE_FORBIDDEN", "관리자 세션으로 요청해 주세요.")


def require_api_admin(request: Request, session: Session, *, write: bool = False) -> None:
    try:
        row = require_admin_session(session, request.cookies.get(COOKIE_NAME))
    except AuthError as error:
        if error.status == 401:
            raise AuthError(401, "AUTH_REQUIRED", "다시 로그인해 주세요.") from None
        raise
    if write:
        tokens = request.headers.getlist("x-csrf-token")
        require_csrf(row, tokens[0] if len(tokens) == 1 else None)


def ready_database(request: Request) -> Database:
    database = request.app.state.database
    code = database.readiness_code()
    if code is not None:
        raise AuthError(503, code, "서버 연결을 확인하지 못했습니다. 잠시 후 다시 시도해 주세요.")
    return database


ReadyDatabase = Annotated[Database, Depends(ready_database)]


def require_origin(request: Request) -> None:
    if request.headers.getlist("origin") != [request.app.state.settings.app_origin]:
        raise AuthError(403, "ORIGIN_REJECTED", "허용되지 않은 요청입니다.")


def _unique_json_object(pairs) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON key")
        value[key] = item
    return value


async def read_json_bounded(request: Request, max_body_bytes: int) -> dict:
    types = request.headers.getlist("content-type")
    if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
        raise AuthError(415, "JSON_REQUIRED", "JSON 형식으로 요청해 주세요.")
    lengths = request.headers.getlist("content-length")
    if len(lengths) > 1:
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.")
    if lengths:
        try:
            size = int(lengths[0])
        except ValueError:
            raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.") from None
        if size < 0:
            raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.")
        if size > max_body_bytes:
            raise AuthError(413, "BODY_TOO_LARGE", "요청이 너무 큽니다.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_body_bytes:
            raise AuthError(413, "BODY_TOO_LARGE", "요청이 너무 큽니다.")
        body.extend(chunk)
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_json_object)
    except ValueError, RecursionError:
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.") from None
    if not isinstance(value, dict):
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.")
    return value


async def read_json(request: Request) -> dict:
    return await read_json_bounded(request, MAX_BODY_BYTES)


@router.get("/session")
def current_session(request: Request, database: ReadyDatabase) -> dict:
    return session_status(database.engine, request.cookies.get(COOKIE_NAME))


@router.post("/login", dependencies=[Depends(require_origin)])
async def sign_in(request: Request, response: Response, database: ReadyDatabase) -> dict:
    body = await read_json(request)
    if set(body) != {"password"} or not isinstance(body["password"], str):
        raise AuthError(422, "INVALID_INPUT", "비밀번호 입력 형식을 확인해 주세요.")
    try:
        validate_password(body["password"])
    except PasswordValidationError:
        raise AuthError(
            422, "INVALID_INPUT", "비밀번호 입력 길이와 형식을 확인해 주세요."
        ) from None
    token, payload = await run_in_threadpool(
        login, database.engine, body["password"], request.cookies.get(COOKIE_NAME)
    )
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_MAX_AGE,
        expires=datetime.fromisoformat(payload["expires_at"]),
        httponly=True,
        secure=request.app.state.settings.app_origin.startswith("https://"),
        samesite="strict",
        path="/",
    )
    return payload


@router.post("/logout", status_code=204, dependencies=[Depends(require_origin)])
async def sign_out(request: Request, database: ReadyDatabase) -> Response:
    if await read_json(request) != {}:
        raise AuthError(422, "INVALID_INPUT", "입력 형식을 확인해 주세요.")
    tokens = request.headers.getlist("x-csrf-token")
    await run_in_threadpool(
        logout,
        database.engine,
        request.cookies.get(COOKIE_NAME),
        tokens[0] if len(tokens) == 1 else None,
    )
    response = Response(status_code=204)
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="strict",
        secure=request.app.state.settings.app_origin.startswith("https://"),
    )
    return response
