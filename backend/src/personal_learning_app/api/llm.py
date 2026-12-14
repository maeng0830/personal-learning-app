"""관리자 전용 목적별 LLM 설정입니다. 명시적 모델 목록 갱신만 외부 조회를 수행합니다."""

import asyncio
import re
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Annotated, get_args

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from personal_learning_app import openai_request
from personal_learning_app.api.auth import (
    ReadyDatabase,
    read_json,
    require_api_admin,
    require_origin,
    require_session_auth,
)
from personal_learning_app.auth import AuthError
from personal_learning_app.learning_models import LearningControl, LlmModelCatalog, LlmPolicy
from personal_learning_app.llm_budget import budget_view, usage_view
from personal_learning_app.openai_client import execution_approved, list_models, openai_api_key
from personal_learning_app.openai_request import Model, OpenAIPolicy, Purpose

router = APIRouter(prefix="/api/v1/llm", dependencies=[Depends(require_session_auth)])


def _policy_view(row: dict | None, key_available: bool) -> dict:
    if row is None:
        return {"version": 0, "status": "UNSET"}
    try:
        policy = OpenAIPolicy.model_validate(row)
    except ValidationError:
        return {"version": row["version"], "status": "UNSUPPORTED"}
    if policy.model not in openai_request.PRICES:
        status = "PRICE_UNAVAILABLE"
    elif not key_available:
        status = "KEY_UNAVAILABLE"
    else:
        status = "CONFIGURED"
    return policy.model_dump() | {"status": status}


@router.get("/budget")
def get_budget(request: Request, database: ReadyDatabase) -> dict:
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        if request.query_params:
            raise AuthError(422, "INVALID_INPUT", "조회 조건을 확인해 주세요.")
        result = budget_view(session, session.get(LearningControl, 1))
        require_api_admin(request, session)
        return result | {"execution_approved": execution_approved()}


@router.get("/usage")
def get_usage(request: Request, database: ReadyDatabase) -> dict:
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        params = request.query_params
        month, page = params.get("month"), params.get("page", "1")
        if (
            set(params) - {"month", "page"}
            or len(params.multi_items()) != len(params)
            or (month is not None and not re.fullmatch(r"[1-9][0-9]{3}-(0[1-9]|1[0-2])", month))
            or not re.fullmatch(r"[1-9][0-9]{0,5}", page)
        ):
            raise AuthError(422, "INVALID_INPUT", "조회할 월과 페이지를 확인해 주세요.")
        result = usage_view(
            session,
            session.get(LearningControl, 1),
            date.fromisoformat(month + "-01") if month else None,
            int(page),
        )
        require_api_admin(request, session)
        return result


def _digest(key: str) -> str:
    return sha256(b"OPENAI:" + key.encode()).hexdigest()


def _catalog(session, key):
    record = session.get(LlmModelCatalog, _digest(key)) if key else None
    discovered = record.models if record else {}
    synced = record.synced_at if record else None
    supported = get_args(Model.__value__)
    today = datetime.now(UTC).date().isoformat()
    models = []
    for name in [*supported, *sorted(discovered.keys() - set(supported))]:
        shutdown = discovered.get(name)
        if shutdown and shutdown <= today:
            status = "RETIRED"
        elif name not in supported:
            status = "UNVERIFIED"
        elif name not in openai_request.PRICES:
            status = "UNPRICED"
        elif synced and name not in discovered:
            status = "CHECK_ACCESS"
        else:
            status = "SELECTABLE"
        models.append({"id": name, "status": status, "shutdown_date": shutdown})
    return {
        "models": models,
        "synced_at": synced,
        "last_error": record.last_error if record else None,
        "sync_enabled": bool(key and execution_approved()),
    }


def _choices(session, key):
    return [m["id"] for m in _catalog(session, key)["models"] if m["status"] == "SELECTABLE"]


@router.get("/models")
def models(request: Request, database: ReadyDatabase) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session)
        if request.query_params:
            raise AuthError(422, "INVALID_INPUT", "조회 조건을 확인해 주세요.")
        return _catalog(session, openai_api_key())


# 갱신끼리는 배타적으로, 목적별 저장끼리는 동시에 실행합니다.
CATALOG_LOCK = 22143598


@router.post("/models/sync", dependencies=[Depends(require_origin)])
def sync_models(
    request: Request, database: ReadyDatabase, body: Annotated[dict, Depends(read_json)]
) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        if request.query_params or body:
            raise AuthError(422, "INVALID_INPUT", "갱신할 때 빈 객체만 보내세요.")
        key = openai_api_key()
        if not key or not execution_approved():
            raise AuthError(409, "NOT_CONFIGURED", "서버 키와 전송 허용 설정을 확인하세요.")
    with Session(database.engine) as session, session.begin():
        if not session.scalar(select(func.pg_try_advisory_xact_lock(CATALOG_LOCK))):
            raise AuthError(409, "SYNC_BUSY", "이미 모델 목록을 갱신 중입니다.")
        # 외부 응답을 기다리는 동안 관리자·로그인 세션 행을 잠그지 않습니다.
        discovered, error = asyncio.run(list_models(key))
        require_api_admin(request, session, write=True)
        if key != openai_api_key() or not execution_approved():
            raise AuthError(409, "CONFIGURATION_CONFLICT", "서버 설정이 바뀌었습니다.")
        digest = _digest(key)
        record = session.get(LlmModelCatalog, digest)
        if record is None:
            record = LlmModelCatalog(key_digest=digest, models={})
            session.add(record)
        record.last_error = error
        if discovered is not None:
            record.models = discovered
            record.synced_at = datetime.now(UTC)
        session.flush()
        return _catalog(session, key)


@router.get("/policies")
def list_policies(request: Request, database: ReadyDatabase) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session)
        if request.query_params:
            raise AuthError(422, "INVALID_INPUT", "조회 조건을 확인해 주세요.")
        rows = {
            row["purpose"]: dict(row)
            for row in session.execute(select(LlmPolicy.__table__)).mappings()
        }
        require_api_admin(request, session)
        key = openai_api_key()
        choices = _choices(session, key)
    key_available = key is not None
    return {
        "key_available": key_available,
        "models": choices,
        "policies": {
            purpose: _policy_view(rows.get(purpose), key_available)
            for purpose in get_args(Purpose.__value__)
        },
    }


@router.put("/policies/{purpose}", dependencies=[Depends(require_origin)])
def save_policy(
    purpose: str,
    request: Request,
    database: ReadyDatabase,
    body: Annotated[dict, Depends(read_json)],
) -> dict:
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        expected = body.get("expected_version")
        if (
            request.query_params
            or type(expected) is not int
            or not 0 <= expected < 2**31 - 1
            or set(body)
            != {"expected_version", "provider", "model", "max_output_tokens", "timeout_seconds"}
        ):
            raise AuthError(422, "INVALID_INPUT", "설정 항목과 버전을 확인해 주세요.")
        try:
            policy = OpenAIPolicy(
                purpose=purpose,
                version=expected + 1,
                provider=body["provider"],
                model=body["model"],
                max_output_tokens=body["max_output_tokens"],
                timeout_seconds=body["timeout_seconds"],
            )
        except ValidationError:
            raise AuthError(
                422, "INVALID_INPUT", "지원하는 모델과 설정 범위를 확인해 주세요."
            ) from None
        if policy.model not in openai_request.PRICES:
            raise AuthError(409, "PRICE_UNAVAILABLE", "모델의 등록 단가를 확인할 수 없습니다.")
        key = openai_api_key()
        if key is None:
            raise AuthError(409, "KEY_UNAVAILABLE", "서버의 OpenAI 키 설정을 확인해 주세요.")

        if not session.scalar(select(func.pg_try_advisory_xact_lock_shared(CATALOG_LOCK))):
            raise AuthError(409, "SYNC_BUSY", "모델 목록 갱신 후 다시 저장하세요.")
        if policy.model not in _choices(session, key):
            raise AuthError(409, "MODEL_UNAVAILABLE", "현재 선택할 수 없는 모델입니다.")

        # 최초 등록과 변경 모두 하나의 SQL 문으로 버전 비교와 쓰기를 처리합니다.
        if expected == 0:
            statement = (
                insert(LlmPolicy)
                .values(**policy.model_dump())
                .on_conflict_do_nothing(index_elements=[LlmPolicy.purpose])
            )
        else:
            statement = (
                update(LlmPolicy)
                .where(LlmPolicy.purpose == purpose, LlmPolicy.version == expected)
                .values(**policy.model_dump(exclude={"purpose"}))
            )
        if session.scalar(statement.returning(LlmPolicy.version)) is None:
            raise AuthError(409, "CONFIGURATION_CONFLICT", "최신 설정을 다시 확인해 주세요.")
        require_api_admin(request, session, write=True)
        return policy.model_dump() | {"status": "CONFIGURED"}
