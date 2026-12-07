from uuid import uuid4

import pytest
from knowledge_helpers import assert_error
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_quiz_generation_execution import ready as ready
from test_quiz_generation_finalization import add_second_slot
from test_quiz_generation_finalization import finishing as finishing
from test_quiz_generation_service import client, invoke
from test_quiz_generation_service import running as running
from test_quiz_item_storage import prepared as prepared
from test_quiz_today_api import GENERATE, TODAY

from personal_learning_app.api import quiz as api
from personal_learning_app.auth import AuthError
from personal_learning_app.learning_models import DailySession, LearningControl, QuizGenerationJob
from personal_learning_app.quiz_storage import QuizStorageError

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("blocked", ["BLOCKED_BY_RECOVERY", "BLOCKED_BY_BUDGET"])
@pytest.mark.parametrize("outcome", ["READY", "PARTIAL", "FAILED"])
def test_blocked_completed_ledger_finishes_without_calls_or_reset(
    finishing, signed_in, blocked, outcome
):
    p = finishing
    if outcome == "PARTIAL":
        add_second_slot(p)
    invoke(
        p,
        client(p, items=[] if outcome == "FAILED" else [p.output]),
        slot_nos=(1, 2) if outcome == "PARTIAL" else (1,),
    )
    if outcome != "READY":
        for _ in range(2):
            p.request_id, p.attempt_id = uuid4(), uuid4()
            invoke(p, client(p, items=[]), slot_nos=(2,) if outcome == "PARTIAL" else (1,))
    with Session(p.engine) as session, session.begin():
        epoch = uuid4() if blocked == "BLOCKED_BY_RECOVERY" else None
        session.execute(update(LearningControl).values(recovery_epoch=epoch))
        session.execute(
            update(QuizGenerationJob).values(
                status=blocked,
                execution_token=None,
                lease_expires_at=None,
                recovery_epoch=epoch,
                recovery_previous_status="RUNNING" if epoch else None,
                recovery_approved_at=func.clock_timestamp() if epoch else None,
            )
        )
        session.execute(update(DailySession).values(generation_status=blocked))
    before = database_state(p.engine)
    # API에 client/비용 허가가 없어도 기존 결과의 공개/실패 마감에는 새 호출이 없습니다.
    assert signed_in.app.state.learning_llm is None
    assert not signed_in.app.state.scripted_generation_allowed
    response = signed_in.get(TODAY)
    assert response.status_code == 200 and response.json()["generation_action"] == "RESUME"
    assert database_state(p.engine) == before
    response = signed_in.post(GENERATE, json={})
    assert response.status_code == 200, response.text
    assert response.json()["session"]["generation_status"] == outcome
    assert response.json()["job"]["id"] == str(p.job_id)
    after = database_state(p.engine)
    for table in (
        "generation_requests",
        "generation_request_slots",
        "generation_attempts",
        "quiz_items",
        "quiz_item_claims",
    ):
        assert after[table] == before[table]
    assert after["quiz_generation_jobs"][0] == before["quiz_generation_jobs"][0] | dict(
        status="FAILED" if outcome == "FAILED" else "SUCCEEDED",
        recovery_previous_status=None,
    )
    assert signed_in.post(GENERATE, json={}).json() == response.json()
    assert database_state(p.engine) == after


@pytest.mark.parametrize("guard", ["approval", "auth", "knowledge", "date"])
def test_blocked_completion_preserves_all_rows_when_boundary_rejects(
    finishing, signed_in, monkeypatch, guard
):
    p = finishing
    invoke(p, client(p))
    with Session(p.engine) as session, session.begin():
        epoch = uuid4() if guard == "approval" else None
        status = "BLOCKED_BY_RECOVERY" if epoch else "BLOCKED_BY_BUDGET"
        session.execute(update(LearningControl).values(recovery_epoch=epoch))
        session.execute(
            update(QuizGenerationJob).values(
                status=status,
                execution_token=None,
                lease_expires_at=None,
                recovery_epoch=epoch,
                recovery_previous_status="RUNNING" if epoch else None,
            )
        )
        session.execute(update(DailySession).values(generation_status=status))
        deadline = session.scalar(select(DailySession.deadline_at))
    code, status_code = "RECOVERY_APPROVAL_REQUIRED", 409
    if guard == "auth":
        original, calls = api.require_api_admin, []

        def reject(request, session, **kwargs):
            original(request, session, **kwargs)
            calls.append(True)
            if len(calls) == 2:
                raise AuthError(401, "AUTH_REQUIRED", "세션 만료")

        monkeypatch.setattr(api, "require_api_admin", reject)
        code, status_code = "AUTH_REQUIRED", 401
    elif guard == "knowledge":

        def expired(session, plan):
            raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")

        monkeypatch.setattr(api, "_check_current_knowledge", expired)
        code = "GENERATION_KNOWLEDGE_PENDING"
    elif guard == "date":
        monkeypatch.setattr(api, "_now", lambda _: deadline)
        code = "DATE_CHANGED"
    before = database_state(p.engine)
    assert_error(signed_in.post(GENERATE, json={}), status_code, code)
    assert database_state(p.engine) == before
