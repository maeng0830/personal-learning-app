from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from personal_learning_app.api.auth import ReadyDatabase, require_api_admin, require_session_auth
from personal_learning_app.auth import AuthError
from personal_learning_app.learning_queries import learning_summary_view
from personal_learning_app.quiz_storage import _now

router = APIRouter(prefix="/api/v1/learning", dependencies=[Depends(require_session_auth)])


@router.get("/summary")
def summary(request: Request, database: ReadyDatabase):
    engine = database.engine.execution_options(isolation_level="REPEATABLE READ")
    with Session(engine) as session, session.begin():
        require_api_admin(request, session)
        if request.query_params:
            raise AuthError(422, "INVALID_INPUT", "조회 조건을 확인해 주세요.")
        payload = learning_summary_view(session, _now(session))
        require_api_admin(request, session)
        return payload
