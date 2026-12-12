"""관리자 전용 목적별 LLM 설정입니다. 조회·변경 중에는 외부 요청을 하지 않습니다."""

from typing import Annotated, get_args

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from sqlalchemy import select, update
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
from personal_learning_app.learning_models import LearningControl, LlmPolicy
from personal_learning_app.llm_budget import budget_view
from personal_learning_app.openai_client import execution_approved, openai_api_key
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
    key_available = openai_api_key() is not None
    return {
        "key_available": key_available,
        "models": [model for model in get_args(Model.__value__) if model in openai_request.PRICES],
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
        if openai_api_key() is None:
            raise AuthError(409, "KEY_UNAVAILABLE", "서버의 OpenAI 키 설정을 확인해 주세요.")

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
