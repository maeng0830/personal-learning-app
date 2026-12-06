import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import event, func, select, text, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for
from test_quiz_generation_execution import ready as ready
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import (
    quiz_generation_execution,
    quiz_generation_requests,
    quiz_generation_service,
    quiz_item_storage,
)
from personal_learning_app.knowledge_imports import start_import, update_scope
from personal_learning_app.learning_llm import LearningLlmError
from personal_learning_app.learning_llm_testing import ScriptedLearningLlmClient, ScriptedStep
from personal_learning_app.learning_models import DailySession, LearningControl, QuizGenerationJob
from personal_learning_app.quiz_generation_execution import claim_generation, release_generation
from personal_learning_app.quiz_generation_service import generate_scripted_drafts
from personal_learning_app.quiz_item_storage import ensure_generation_slots
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def running(ready, database_settings, monkeypatch):
    p = ready
    p.settings = database_settings
    p.request_id, p.attempt_id = uuid4(), uuid4()
    monkeypatch.setattr(quiz_generation_requests, "_now", lambda _: p.now)
    monkeypatch.setattr(quiz_generation_service, "_now", lambda _: p.now)
    with Session(p.engine) as session, session.begin():
        p.claim = claim_generation(session, p.job_id)
    return p


def client(p, *, items=None, error=None, release=None):
    response = (
        json.dumps({"schema_version": 1, "items": [p.output] if items is None else items}).encode()
        if error is None
        else None
    )
    return ScriptedLearningLlmClient(
        [ScriptedStep(p.request_id, "QUIZ_GENERATION", response, error, release=release)]
    )


def execute(p, llm, **overrides):
    slot_nos = overrides.pop("slot_nos", (1,))
    values = dict(settings=p.settings, learning_llm=llm, budget_allowed=True) | overrides
    return generate_scripted_drafts(
        p.engine, p.claim, p.request_id, p.attempt_id, slot_nos, **values
    )


def invoke(p, llm, **overrides):
    return asyncio.run(execute(p, llm, **overrides))


def current_document(p, revision=43):
    value = document_for(revision=revision)
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    value["claims"] = [c.claim.model_dump(mode="json") for c in p.plan.slots[0].claims]
    return value


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_success_commits_attempt_before_call_releases_connection_and_saves_all_claims(
    running, monkeypatch
):
    p = running
    llm = client(p)
    original = llm.generate_quiz
    calls = []

    async def probe(request):
        assert p.engine.pool.checkedout() == 0
        before = database_state(p.engine)
        assert before["generation_attempts"][0]["status"] == "STARTED"
        assert before["generation_requests"][0]["id"] == request.request_id
        assert before["quiz_items"] == []
        calls.append(request)
        return await original(request)

    monkeypatch.setattr(llm, "generate_quiz", probe)
    result = invoke(p, llm)
    after = database_state(p.engine)
    assert result.called and result.status == "RESPONDED" and len(result.item_ids) == 1
    assert not result.failed_slot_nos and result.error_code is None
    assert len(calls) == 1 and p.engine.pool.checkedout() == 0
    assert after["generation_attempts"][0]["result"]["items"] == [p.output]
    assert len(after["quiz_item_claims"]) == len(p.plan.slots[0].claims) == 2
    assert after["quiz_slots"][0]["status"] == "VALIDATED"
    assert after["daily_sessions"][0]["published_at"] is None
    assert after["quiz_generation_jobs"][0]["status"] == "RUNNING"
    duplicate = invoke(p, llm)
    assert not duplicate.called and duplicate.item_ids == result.item_ids
    assert database_state(p.engine) == after and len(llm.calls) == 1


@pytest.mark.parametrize(
    "permission,code",
    [(False, "BUDGET_UNAVAILABLE"), (1, "GENERATION_PERMISSION_INVALID")],
)
def test_denied_permission_never_registers_or_calls(running, permission, code):
    p = running
    llm = client(p)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match=code):
        invoke(p, llm, budget_allowed=permission)
    assert not llm.calls and database_state(p.engine) == before


@pytest.mark.parametrize("kind", ["production", "missing", "foreign_client"])
def test_environment_and_configuration_guards_run_before_database_access(running, kind):
    p = running
    llm = None if kind == "missing" else object() if kind == "foreign_client" else client(p)
    before = database_state(p.engine)
    options = (
        {"settings": p.settings.model_copy(update={"app_env": "production"})}
        if kind == "production"
        else {}
    )
    with pytest.raises(
        QuizStorageError,
        match="SCRIPTED_EXECUTION_FORBIDDEN|NOT_CONFIGURED|SCRIPTED_CLIENT_REQUIRED",
    ):
        invoke(p, llm, **options)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("code", ["RATE_LIMITED", "TIMEOUT", "PERMANENT_ERROR", "INVALID_OUTPUT"])
def test_normalized_errors_are_recorded_once_without_automatic_retry(running, code):
    p = running
    llm = client(p, error=LearningLlmError(code, retry_after_seconds=10))
    result = invoke(p, llm)
    before = database_state(p.engine)
    assert result.status == ("RESPONDED" if code == "INVALID_OUTPUT" else "FAILED")
    assert result.failed_slot_nos == ((1,) if code == "INVALID_OUTPUT" else ())
    assert result.error_code == (None if code == "INVALID_OUTPUT" else code)
    assert before["quiz_items"] == [] and len(llm.calls) == 1
    assert not invoke(p, llm).called
    assert database_state(p.engine) == before


def test_quality_failure_can_use_new_request_but_transport_retry_keeps_original(running):
    p = running
    invoke(p, client(p, error=LearningLlmError("RATE_LIMITED")))
    p.now += timedelta(seconds=4)
    p.attempt_id = uuid4()
    invoke(p, client(p, items=[]))
    p.request_id, p.attempt_id = uuid4(), uuid4()
    result = invoke(p, client(p))
    after = database_state(p.engine)
    assert result.status == "RESPONDED" and len(result.item_ids) == 1
    assert sorted(r["attempt_no"] for r in after["generation_attempts"]) == [1, 1, 2]
    assert sorted(r["quality_round"] for r in after["generation_request_slots"]) == [1, 2]


@pytest.mark.parametrize("phase", ["before", "during"])
@pytest.mark.parametrize(
    "change", ["disabled", "syncing", "withdrawn", "content", "objective", "missing", "expired"]
)
def test_current_gate_checks_every_supplied_claim_before_and_after_call(
    running, monkeypatch, phase, change
):
    p = running
    llm = client(p)

    def mutate():
        if change == "disabled":
            with Session(p.engine) as session, session.begin():
                update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
        elif change == "syncing":
            with Session(p.engine) as session, session.begin():
                start_import(session, "knowledge-r43")
        else:
            value = current_document(p)
            # 첫 문항이 인용하지 않은 두 번째 핵심 Claim도 검사해야 합니다.
            target = value["claims"][1]
            if change == "withdrawn":
                target["verification"].update(
                    revision=2, status="CONTRADICTED", record_id="verification:demo:withdrawn:2"
                )
            elif change == "content":
                target["statement"] += " changed"
                projection = {k: target[k] for k in ("concept_id", "statement", "qualifiers")}
                digest = sha256(
                    json.dumps(
                        projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest()
                target["claim_content_hash"] = target["study"]["claim_content_hash"] = digest
                target["verification"].update(
                    revision=2, record_id="verification:demo:changed:2", claim_content_hash=digest
                )
            elif change == "objective":
                value["concepts"][0]["learning_objectives"] = ["UNDERSTAND"]
            elif change == "missing":
                value["claims"].pop()
            else:
                with p.engine.connect() as connection:
                    now = connection.scalar(select(func.clock_timestamp()))
                target["verification"].update(
                    revision=2,
                    record_id="verification:demo:expired:2",
                    valid_until=(now - timedelta(seconds=1)).isoformat(),
                )
            apply(p.engine, value)

    if phase == "before":
        mutate()
        before = database_state(p.engine)
    else:
        original = llm.generate_quiz

        async def changed(request):
            value = await original(request)
            await asyncio.to_thread(mutate)
            return value

        monkeypatch.setattr(llm, "generate_quiz", changed)
    with pytest.raises(QuizStorageError, match="GENERATION_KNOWLEDGE_PENDING"):
        invoke(p, llm)
    after = database_state(p.engine)
    assert after["quiz_items"] == []
    if phase == "before":
        assert after == before and not llm.calls
    else:
        assert len(llm.calls) == 1 and after["generation_attempts"][0]["status"] == "STARTED"


def test_same_content_new_verified_revision_during_call_preserves_original_input(
    running, monkeypatch
):
    p = running
    llm = client(p)
    original = llm.generate_quiz

    async def changed(request):
        result = await original(request)
        value = current_document(p)
        for number, fixed in enumerate(value["claims"]):
            fixed["verification"].update(revision=2, record_id=f"verification:demo:new:{number}:2")
        await asyncio.to_thread(apply, p.engine, value)
        return result

    monkeypatch.setattr(llm, "generate_quiz", changed)
    assert invoke(p, llm).item_ids
    after = database_state(p.engine)
    assert all(r["verification_revision"] == 1 for r in after["quiz_item_claims"])
    assert after["generation_requests"][0]["input_snapshot"]["slots"] == [
        p.plan.slots[0].model_dump(mode="json")
    ]


@pytest.mark.parametrize("change", ["reclaim", "restore", "pending", "date"])
def test_late_results_do_not_write_after_execution_or_learning_boundary_changes(
    running, monkeypatch, change
):
    p = running
    llm = client(p)
    original = llm.generate_quiz

    async def changed(request):
        value = await original(request)
        if change == "restore":
            await asyncio.to_thread(prepare_restore, p.engine)
        elif change == "date":
            p.now += timedelta(days=1)
            monkeypatch.setattr("personal_learning_app.quiz_item_storage._now", lambda _: p.now)
        else:

            def mutate():
                with Session(p.engine) as session, session.begin():
                    if change == "reclaim":
                        release_generation(session, p.claim)
                        assert (
                            claim_generation(session, p.job_id).execution_token
                            != p.claim.execution_token
                        )
                    else:
                        session.execute(
                            update(LearningControl).values(projection_rebuild_required=True)
                        )

            await asyncio.to_thread(mutate)
        return value

    monkeypatch.setattr(llm, "generate_quiz", changed)
    with pytest.raises(
        QuizStorageError,
        match="EXECUTION_REPLACED|RECOVERY_REQUIRED|LEARNING_STATE_PENDING|DATE_CHANGED",
    ):
        invoke(p, llm)
    after = database_state(p.engine)
    assert after["quiz_items"] == [] and after["generation_attempts"][0]["status"] == "STARTED"


def test_duplicate_inflight_call_and_cancellation_preserve_started_without_second_call(running):
    p = running

    async def scenario():
        gate = asyncio.Event()
        llm = client(p, release=gate)
        task = asyncio.create_task(execute(p, llm))
        try:
            async with asyncio.timeout(5):
                while not llm.calls:
                    await asyncio.sleep(0.01)
            before = await asyncio.to_thread(database_state, p.engine)
            duplicate = await execute(p, llm)
            assert not duplicate.called and duplicate.status == "STARTED"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(llm.calls) == 1
            assert await asyncio.to_thread(database_state, p.engine) == before
        finally:
            task.cancel()
            gate.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_timeout_is_recorded_without_holding_a_connection(running, monkeypatch):
    p = running
    monkeypatch.setattr(quiz_generation_service, "SCRIPTED_CALL_TIMEOUT_SECONDS", 0.01)
    result = invoke(p, client(p, release=asyncio.Event()))
    assert result.status == "FAILED" and result.error_code == "TIMEOUT"
    assert p.engine.pool.checkedout() == 0


@pytest.mark.parametrize("phase", ["prepare_commit", "result_commit", "item_insert"])
def test_storage_failures_never_call_before_commit_or_keep_partial_result(running, phase):
    p = running
    llm = client(p)
    commits = []
    reached = []

    def commit(connection):
        commits.append(True)
        if phase == "prepare_commit" or (phase == "result_commit" and len(commits) == 2):
            reached.append(True)
            raise RuntimeError("injected generation service failure")

    def write(conn, cursor, statement, parameters, context, executemany):
        if phase == "item_insert" and statement.startswith("INSERT INTO quiz_item_claims"):
            reached.append(True)
            raise RuntimeError("injected generation service failure")

    before = database_state(p.engine)
    event.listen(p.engine, "commit", commit)
    event.listen(p.engine, "before_cursor_execute", write)
    try:
        with pytest.raises(RuntimeError, match="injected generation service failure"):
            invoke(p, llm)
        assert reached
    finally:
        event.remove(p.engine, "commit", commit)
        event.remove(p.engine, "before_cursor_execute", write)
    after = database_state(p.engine)
    assert after["quiz_items"] == after["quiz_item_claims"] == []
    if phase == "prepare_commit":
        assert not llm.calls and after == before
    else:
        assert len(llm.calls) == 1 and after["generation_attempts"][0]["status"] == "STARTED"
    assert p.engine.pool.checkedout() == 0


def test_batch_keeps_successful_draft_and_only_regenerates_failed_slot(running):
    p = running
    first = p.plan.slots[0]
    second = first.model_copy(
        update={
            "slot_no": 2,
            "unit": first.unit.model_copy(update={"objective": "UNDERSTAND"}),
            "recipe": first.recipe.model_copy(update={"objective": "UNDERSTAND"}),
        }
    )
    p.plan = p.plan.model_copy(update={"slots": (first, second)})
    with Session(p.engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(input_snapshot=p.plan.model_dump(mode="json"))
        )
        session.execute(update(DailySession).values(planned_count=2))
        ensure_generation_slots(session, p.job_id)
    llm = client(p)
    result = invoke(p, llm, slot_nos=(1, 2))
    assert len(result.item_ids) == 1 and result.failed_slot_nos == (2,)
    before = database_state(p.engine)
    p.request_id, p.attempt_id = uuid4(), uuid4()
    result = invoke(
        p,
        client(p, items=[generated_item(2, question="두 번째 개발용 질문입니다.")]),
        slot_nos=(2,),
    )
    after = database_state(p.engine)
    assert len(result.item_ids) == 1 and not result.failed_slot_nos
    assert before["quiz_items"][0] in after["quiz_items"]
    assert len(after["quiz_items"]) == len(after["generation_attempts"]) == 2


@pytest.mark.parametrize("near_midnight", [False, True])
def test_call_renews_short_lease_but_never_starts_without_timeout_margin(
    running, monkeypatch, near_midnight
):
    p = running
    if near_midnight:
        with Session(p.engine) as session:
            p.now = session.get(DailySession, p.daily_id).deadline_at - timedelta(seconds=20)
        monkeypatch.setattr(quiz_item_storage, "_now", lambda _: p.now)
        monkeypatch.setattr(quiz_generation_execution, "_now", lambda _: p.now)
    deadline = p.now + timedelta(seconds=10)
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(lease_expires_at=deadline))
    before = database_state(p.engine)
    llm = client(p)
    if near_midnight:
        with pytest.raises(QuizStorageError, match="GENERATION_CALL_WINDOW_TOO_SHORT"):
            invoke(p, llm)
        assert not llm.calls and database_state(p.engine) == before
    else:
        assert invoke(p, llm).item_ids
        assert database_state(p.engine)["quiz_generation_jobs"][0]["lease_expires_at"] > deadline


@pytest.mark.parametrize("phase", ["prepare", "result"])
def test_evidence_expiry_during_dml_rolls_back_attempt_or_draft(running, monkeypatch, phase):
    p = running
    llm = client(p)
    reached = []
    target = "UPDATE quiz_slots" if phase == "prepare" else "INSERT INTO quiz_item_claims"
    original = quiz_generation_service.claim_eligibility

    def wrote(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(target):
            reached.append(True)

    def expiring(*args, **kwargs):
        gate = original(*args, **kwargs)
        if reached:
            gate.update(eligible=False, reasons=["EVIDENCE_EXPIRED"])
        return gate

    before = database_state(p.engine)
    event.listen(p.engine, "after_cursor_execute", wrote)
    monkeypatch.setattr(quiz_generation_service, "claim_eligibility", expiring)
    try:
        with pytest.raises(QuizStorageError, match="GENERATION_KNOWLEDGE_PENDING"):
            invoke(p, llm)
        assert reached
    finally:
        event.remove(p.engine, "after_cursor_execute", wrote)
    after = database_state(p.engine)
    if phase == "prepare":
        assert not llm.calls and after == before
    else:
        assert len(llm.calls) == 1 and after["quiz_items"] == []
        assert after["generation_attempts"][0]["status"] == "STARTED"


@pytest.mark.parametrize("phase", ["slot_write", "last_gate", "final_boundary"])
def test_preparation_must_still_have_timeout_margin_immediately_before_commit(
    running, monkeypatch, phase
):
    p = running
    before = database_state(p.engine)
    llm = client(p)
    reached = []

    def advance():
        reached.append(True)
        p.now += timedelta(seconds=40)

    def wrote(conn, cursor, statement, parameters, context, executemany):
        if phase == "slot_write" and statement.startswith("UPDATE quiz_slots"):
            advance()

    original_gate = quiz_generation_service._check_current_knowledge
    gates = []

    def checked(session, request):
        original_gate(session, request)
        gates.append(True)
        if phase == "last_gate" and len(gates) == 2:
            advance()

    original_boundary = quiz_generation_service._boundary

    def boundary(*args):
        original_boundary(*args)
        if phase == "final_boundary":
            advance()

    monkeypatch.setattr(quiz_generation_service, "_check_current_knowledge", checked)
    monkeypatch.setattr(quiz_generation_service, "_boundary", boundary)
    event.listen(p.engine, "after_cursor_execute", wrote)
    try:
        with pytest.raises(QuizStorageError, match="GENERATION_CALL_WINDOW_TOO_SHORT"):
            invoke(p, llm)
        assert reached
    finally:
        event.remove(p.engine, "after_cursor_execute", wrote)
    assert not llm.calls and database_state(p.engine) == before
    assert p.engine.pool.checkedout() == 0


def test_import_waits_for_result_transaction_then_preserves_private_draft(running):
    p = running
    paused, resume = Event(), Event()

    def pause(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO quiz_item_claims"):
            paused.set()
            assert resume.wait(10)

    event.listen(p.engine, "after_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(2) as pool:
            call = pool.submit(invoke, p, client(p))
            try:
                assert paused.wait(10)
                importing = pool.submit(apply, p.engine, current_document(p))
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    with p.engine.connect() as connection:
                        blocked = connection.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname=current_database() AND wait_event_type='Lock'"
                            )
                        )
                    if blocked:
                        break
                    assert not importing.done()
                    sleep(0.01)
                assert blocked and not importing.done()
            finally:
                resume.set()
            assert call.result(timeout=10).item_ids
            assert importing.result(timeout=10).outcome == "APPLIED"
    finally:
        resume.set()
        event.remove(p.engine, "after_cursor_execute", pause)
    after = database_state(p.engine)
    assert after["generation_attempts"][0]["status"] == "RESPONDED"
    assert len(after["quiz_items"]) == 1 and len(after["knowledge_imports"]) == 2
