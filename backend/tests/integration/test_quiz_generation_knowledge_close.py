import copy
import json
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply
from test_quiz_generation_execution import ready as ready
from test_quiz_generation_finalization import finishing as finishing
from test_quiz_generation_service import client, current_document, invoke
from test_quiz_generation_service import running as running
from test_quiz_item_storage import prepared as prepared
from test_quiz_outcome_storage import mcq
from test_quiz_response_input import submission
from test_quiz_today_api import GENERATE, TODAY
from test_quiz_today_api import available as available

from personal_learning_app import quiz_outcome_storage, quiz_response_storage
from personal_learning_app.api import quiz as api
from personal_learning_app.knowledge import Claim
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_llm import ClaimContext
from personal_learning_app.learning_models import DailySession, LearningControl, QuizGenerationJob
from personal_learning_app.learning_worker import _generation_step
from personal_learning_app.quiz_generation_finalization import close_generation_for_knowledge
from personal_learning_app.quiz_item_storage import ensure_generation_slots
from personal_learning_app.quiz_progress import abandoned_at_deadline, close_abandoned_session
from personal_learning_app.quiz_storage import QuizStorageError, _lock_control

pytestmark = pytest.mark.integration


def close(p):
    with Session(p.engine) as session, session.begin():
        return close_generation_for_knowledge(session, p.job_id)


def independent_slot(p):
    value = current_document(p)
    concept = copy.deepcopy(value["concepts"][0])
    concept.update(concept_id="concept:demo:other", learning_objectives=["RECALL"])
    value["concepts"].append(concept)
    core = copy.deepcopy(value["claims"][0])
    core.update(claim_id="claim:demo:other", concept_id=concept["concept_id"])
    digest = sha256(
        json.dumps(
            {key: core[key] for key in ("concept_id", "statement", "qualifiers")},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    core["claim_content_hash"] = core["study"]["claim_content_hash"] = digest
    core["verification"].update(claim_content_hash=digest, record_id="verification:demo:other:1")
    core["verification"]["evidence"][0]["evidence_id"] = "evidence:demo:other:1"
    value["claims"].append(core)
    imported = apply(p.engine, value)
    first = p.plan.slots[0]
    second = first.model_copy(
        update={
            "slot_no": 2,
            "unit": first.unit.model_copy(update={"concept_id": concept["concept_id"]}),
            "claims": (
                ClaimContext(
                    vault_id="vault:demo",
                    import_id=imported.import_id,
                    claim=Claim.model_validate(core),
                ),
            ),
        }
    )
    third = first.model_copy(
        update={
            "slot_no": 3,
            "unit": first.unit.model_copy(update={"objective": "UNDERSTAND"}),
            "recipe": first.recipe.model_copy(update={"objective": "UNDERSTAND"}),
        }
    )
    p.plan = p.plan.model_copy(update={"slots": (first, second, third)})
    with Session(p.engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(input_snapshot=p.plan.model_dump(mode="json"))
        )
        session.execute(update(DailySession).values(planned_count=3))
        ensure_generation_slots(session, p.job_id)
    output = generated_item(2, question="별도 개념의 개발용 질문입니다.")
    output["claim_ids"] = [core["claim_id"]]
    return value, output


def test_partial_closure_keeps_only_completed_safe_items_and_original_ledger(finishing):
    p = finishing
    document, second = independent_slot(p)
    invoke(p, client(p, items=[p.output, second]), slot_nos=(1, 2))
    document.update(export_revision=44, manifest_id="knowledge-r44")
    document["claims"][-1]["active"] = False
    apply(p.engine, document)
    before = database_state(p.engine)
    result = close(p)
    assert result.generation_status == "PARTIAL" and len(result.item_ids) == 1
    after = database_state(p.engine)
    assert after["daily_sessions"][0]["planned_count"] == 3
    assert after["daily_sessions"][0]["status"] == "READY"
    assert sorted((s["slot_no"], s["status"]) for s in after["quiz_slots"]) == [
        (1, "VALIDATED"),
        (2, "EXCLUDED"),
        (3, "EXCLUDED"),
    ]
    for table in (
        "generation_requests",
        "generation_request_slots",
        "generation_attempts",
        "quiz_items",
        "quiz_item_claims",
    ):
        assert after[table] == before[table]
    assert (
        after["quiz_generation_jobs"][0]["input_snapshot"]
        == before["quiz_generation_jobs"][0]["input_snapshot"]
    )
    assert close(p) is None and database_state(p.engine) == after
    with pytest.raises(QuizStorageError, match="SESSION_CLOSED"):
        _generation_step(p.engine, p.claim)


@pytest.mark.parametrize("completed", [False, True])
def test_all_permanent_closes_empty_without_reset_or_extra_calls(finishing, completed):
    p = finishing
    if completed:
        invoke(p, client(p))
    document = current_document(p)
    document["claims"][-1]["active"] = False
    apply(p.engine, document)
    before = database_state(p.engine)
    assert _generation_step(p.engine, p.claim) is None
    after = database_state(p.engine)
    assert after["daily_sessions"][0]["generation_status"] == "EMPTY"
    assert after["daily_sessions"][0]["status"] == "NO_VALID_ITEMS"
    assert after["quiz_generation_jobs"][0]["status"] == "CANCELLED"
    assert after["quiz_generation_jobs"][0]["execution_token"] is None
    for table in (
        "generation_requests",
        "generation_request_slots",
        "generation_attempts",
        "quiz_items",
        "quiz_item_claims",
    ):
        assert after[table] == before[table]


def test_transient_scope_block_does_not_close_or_publish(finishing):
    p = finishing
    invoke(p, client(p))
    with Session(p.engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    before = database_state(p.engine)
    assert close(p) is None
    assert database_state(p.engine) == before


def test_failure_after_closure_write_rolls_back_everything(finishing):
    p = finishing
    document = current_document(p)
    document["claims"][-1]["active"] = False
    apply(p.engine, document)
    before = database_state(p.engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE quiz_generation_jobs"):
            raise RuntimeError("closure failure")

    event.listen(p.engine, "after_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="closure failure"):
            close(p)
    finally:
        event.remove(p.engine, "after_cursor_execute", fail)
    assert database_state(p.engine) == before


def test_get_only_predicts_knowledge_change_post_closes_same_day(available, migrated_engine):
    first = available.post(GENERATE, json={}).json()
    from test_knowledge_storage import document_for

    value = document_for(revision=43)
    value["concepts"][0]["learning_objectives"] = [
        "RECALL",
        "UNDERSTAND",
        "COMPARE",
        "APPLY",
        "ANALYZE",
    ]
    value["claims"][0]["active"] = False
    apply(migrated_engine, value)
    before = database_state(migrated_engine)
    assert available.get(TODAY).json()["reason"] == "KNOWLEDGE_CHANGED"
    assert database_state(migrated_engine) == before
    # 호출 허가가 없어져도 기존 작업의 안전한 종료는 가능합니다.
    available.app.state.learning_llm = None
    available.app.state.scripted_generation_allowed = False
    result = available.post(GENERATE, json={})
    assert result.status_code == 200, result.text
    assert result.json()["session"]["generation_status"] == "EMPTY"
    assert result.json()["job"]["id"] == first["job"]["id"]
    after = database_state(migrated_engine)
    assert available.post(GENERATE, json={}).json() == result.json()
    assert database_state(migrated_engine) == after


def test_recovery_approval_is_required_before_knowledge_closure(available, migrated_engine):
    from knowledge_helpers import assert_error
    from test_knowledge_storage import document_for

    available.post(GENERATE, json={})
    value = document_for(revision=43)
    value["claims"][0]["active"] = False
    apply(migrated_engine, value)
    with Session(migrated_engine) as session, session.begin():
        epoch = uuid4()
        session.execute(update(LearningControl).values(recovery_epoch=epoch))
        session.execute(
            update(QuizGenerationJob).values(
                status="BLOCKED_BY_RECOVERY",
                recovery_epoch=epoch,
                recovery_previous_status="QUEUED",
            )
        )
        session.execute(update(DailySession).values(generation_status="BLOCKED_BY_RECOVERY"))
    before = database_state(migrated_engine)
    assert_error(available.post(GENERATE, json={}), 409, "RECOVERY_APPROVAL_REQUIRED")
    assert database_state(migrated_engine) == before
    with Session(migrated_engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(recovery_approved_at=func.clock_timestamp())
        )
    response = available.post(GENERATE, json={})
    assert (
        response.status_code == 200 and response.json()["session"]["generation_status"] == "EMPTY"
    )


def test_private_excluded_draft_never_causes_deadline_abandonment(
    finishing, signed_in, monkeypatch
):
    p = finishing
    document, second = independent_slot(p)
    third = generated_item(3, question="공개되지 않을 다른 목표의 질문입니다.")
    invoke(p, client(p, items=[p.output, second, third]), slot_nos=(1, 2, 3))
    document.update(export_revision=44, manifest_id="knowledge-r44")
    document["claims"][-1]["active"] = False
    document["concepts"][0]["learning_objectives"] = ["RECALL"]
    apply(p.engine, document)
    result = close(p)
    assert result.generation_status == "PARTIAL" and len(result.item_ids) == 1
    p.item_id = result.item_ids[0]
    monkeypatch.setattr(quiz_response_storage, "_now", lambda _: p.now)
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    mcq(p, submission())
    before = database_state(p.engine)
    private = next(s for s in before["quiz_slots"] if s["slot_no"] == 3)
    assert private["status"] == "EXCLUDED"
    assert (
        next(item for item in before["quiz_items"] if item["slot_id"] == private["id"])[
            "invalidated_at"
        ]
        is None
    )
    with Session(p.engine) as session, session.begin():
        _lock_control(session)
        daily = session.scalar(
            select(DailySession).where(DailySession.id == p.daily_id).with_for_update()
        )
        now = daily.deadline_at + timedelta(seconds=1)
        assert not abandoned_at_deadline(session, daily, now)
        close_abandoned_session(session, daily, now)
    assert database_state(p.engine) == before
    monkeypatch.setattr(api, "_now", lambda _: now)
    response = signed_in.get(f"/api/v1/quiz/sessions/{p.daily_id}")
    assert response.status_code == 200 and response.json()["progress"] == "COMPLETED"
    assert len(response.json()["items"]) == response.json()["answered_count"] == 1
    assert database_state(p.engine) == before
