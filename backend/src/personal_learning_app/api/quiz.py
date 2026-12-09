import json
import re
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import ValidationError
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from personal_learning_app.api.auth import (
    ReadyDatabase,
    read_json,
    read_json_bounded,
    require_api_admin,
    require_origin,
    require_session_auth,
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

router = APIRouter(prefix="/api/v1/quiz", dependencies=[Depends(require_session_auth)])
JsonBody = Annotated[dict, Depends(read_json)]


@router.get("/history")
def history(request: Request, database: ReadyDatabase):
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        params = request.query_params
        if any(key not in {"limit", "cursor"} or len(params.getlist(key)) != 1 for key in params):
            raise AuthError(422, "INVALID_INPUT", "조회 조건을 확인해 주세요.")
        limit = params.get("limit", "20")
        if re.fullmatch(r"(?:[1-9][0-9]?|100)", limit) is None:
            raise AuthError(422, "INVALID_INPUT", "조회 개수는 1~100이어야 합니다.")
        limit = int(limit)
        statement = select(DailySession)
        if "cursor" in params:
            cursor = params["cursor"]
            try:
                if len(cursor) != 47 or cursor[10] != "_":
                    raise ValueError
                day, identifier = date.fromisoformat(cursor[:10]), UUID(cursor[11:])
                if cursor != f"{day.isoformat()}_{identifier}":
                    raise ValueError
            except ValueError:
                raise AuthError(422, "INVALID_INPUT", "페이지 위치를 확인해 주세요.") from None
            statement = statement.where(
                tuple_(DailySession.session_date, DailySession.id) < (day, identifier)
            )
        rows = session.scalars(
            statement.order_by(DailySession.session_date.desc(), DailySession.id.desc()).limit(
                limit + 1
            )
        ).all()
        now = _now(session)
        items = [session_view(session, row, now) for row in rows[:limit]]
        last = rows[limit - 1] if len(rows) > limit else None
        payload = dict(
            items=items,
            next_cursor=f"{last.session_date.isoformat()}_{last.id}" if last else None,
        )
        require_api_admin(request, session)
        return payload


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
