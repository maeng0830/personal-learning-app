import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from personal_learning_app.api.auth import (
    ReadyDatabase,
    read_json,
    read_json_bounded,
    require_api_admin,
    require_origin,
)
from personal_learning_app.auth import AuthError
from personal_learning_app.learning_models import DailySession
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_answers import accept_answer, check_answer_commit
from personal_learning_app.quiz_generation_service import _check_current_knowledge
from personal_learning_app.quiz_queries import (
    item_result_view,
    response_status,
    session_result_view,
    session_view,
)
from personal_learning_app.quiz_response import AnswerSubmission
from personal_learning_app.quiz_storage import QuizStorageError, _now
from personal_learning_app.quiz_today import generate_today, today_view


def quiz_auth_boundary(request: Request):
    if request.headers.getlist("authorization"):
        raise AuthError(403, "SCOPE_FORBIDDEN", "관리자 세션으로 요청해 주세요.")


router = APIRouter(prefix="/api/v1/quiz", dependencies=[Depends(quiz_auth_boundary)])
JsonBody = Annotated[dict, Depends(read_json)]


@router.get("/today")
def today(request: Request, database: ReadyDatabase):
    # 인증 행의 공유 잠금은 유지하고 업무 데이터는 한 읽기 snapshot으로 조회합니다.
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        result = today_view(
            session,
            request.app.state.settings,
            request.app.state.learning_llm,
            request.app.state.scripted_generation_allowed,
        )
        require_api_admin(request, session)
        return result


async def answer_body(request: Request):
    return await read_json_bounded(request, 24 * 1024)


@router.post("/items/{item_id}/answers", dependencies=[Depends(require_origin)])
def answer(
    item_id: UUID,
    request: Request,
    response: Response,
    database: ReadyDatabase,
    body: Annotated[dict, Depends(answer_body)],
):
    try:
        submission = AnswerSubmission.model_validate_json(json.dumps(body))
    except ValidationError, ValueError:
        raise AuthError(422, "INVALID_ANSWER", "답변과 확신도 입력을 확인해 주세요.") from None
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        saved, created = accept_answer(session, item_id, submission)
        payload = response_status(session, saved)
        require_api_admin(request, session, write=True)
        if created:
            check_answer_commit(session, saved)
        response.status_code = 201 if created else 200
        return payload


@router.get("/items/{item_id}/result")
def item_result(item_id: UUID, request: Request, database: ReadyDatabase):
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        payload = item_result_view(session, item_id)
        require_api_admin(request, session)
        return payload


@router.get("/sessions/{session_id}/result")
def session_result(session_id: UUID, request: Request, database: ReadyDatabase):
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        daily = session.get(DailySession, session_id)
        if daily is None:
            raise QuizStorageError("SESSION_NOT_FOUND")
        payload = session_result_view(session, daily, _now(session))
        require_api_admin(request, session)
        return payload


@router.post("/today/generate", dependencies=[Depends(require_origin)])
def generate(request: Request, response: Response, database: ReadyDatabase, body: JsonBody):
    if body != {}:
        raise AuthError(422, "INVALID_INPUT", "빈 JSON 객체로 요청해 주세요.")
    with Session(database.engine) as session, session.begin():
        require_api_admin(request, session, write=True)
        result, plan = generate_today(
            session,
            request.app.state.settings,
            request.app.state.learning_llm,
            request.app.state.scripted_generation_allowed,
        )
        require_api_admin(request, session, write=True)
        if plan is not None:
            _check_current_knowledge(session, plan)
        if session_window(_now(session))[0] != result["session_date"]:
            raise QuizStorageError("DATE_CHANGED")
        response.status_code = (
            202
            if result["job"] and result["job"]["status"] in {"QUEUED", "RUNNING", "RETRY_WAIT"}
            else 200
        )
        return result


@router.get("/sessions/{session_id}")
def quiz_session(session_id: UUID, request: Request, database: ReadyDatabase):
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        daily = session.get(DailySession, session_id)
        if daily is None:
            raise QuizStorageError("SESSION_NOT_FOUND")
        result = session_view(session, daily, _now(session), include_questions=True)
        require_api_admin(request, session)
        return result
