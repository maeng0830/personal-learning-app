from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic, sleep
from uuid import uuid4

import pytest
from learning_llm_helpers import generated_item
from sqlalchemy import delete, event, insert, select, text, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import assert_prepared_preserves_data, database_state
from test_knowledge_storage import apply
from test_quiz_generation_execution import ready as ready
from test_quiz_generation_service import client, current_document, invoke
from test_quiz_generation_service import running as running
from test_quiz_item_storage import prepared as prepared

from personal_learning_app import quiz_generation_finalization as finalization
from personal_learning_app import quiz_generation_service
from personal_learning_app.knowledge_imports import start_import, update_scope
from personal_learning_app.learning_llm import (
    GenerationResult,
    LearningLlmError,
    validate_slot_item,
)
from personal_learning_app.learning_models import (
    DailySession,
    LearningControl,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizSlot,
)
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_generation_execution import claim_generation
from personal_learning_app.quiz_generation_finalization import (
    expire_generation,
    finalize_generation,
)
from personal_learning_app.quiz_generation_requests import (
    finish_generation_attempt,
    register_generation_request,
)
from personal_learning_app.quiz_item_storage import ensure_generation_slots, store_generated_item
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def finishing(running, monkeypatch):
    p = running
    monkeypatch.setattr(finalization, "_now", lambda _: p.now)
    return p


def finish(p):
    with Session(p.engine) as session, session.begin():
        return finalize_generation(session, p.claim)


def expire(p):
    with Session(p.engine) as session, session.begin():
        return expire_generation(session, p.job_id)


def add_second_slot(p):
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


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_complete_publishes_once_and_preserves_all_originals(finishing):
    p = finishing
    invoked = invoke(p, client(p))
    before = database_state(p.engine)
    result = finish(p)
    after = database_state(p.engine)
    assert result.generation_status == "READY" and result.item_ids == invoked.item_ids
    assert after["daily_sessions"][0] == before["daily_sessions"][0] | dict(
        status="READY",
        generation_status="READY",
        published_at=p.now,
    )
    assert after["quiz_generation_jobs"][0] == before["quiz_generation_jobs"][0] | dict(
        status="SUCCEEDED",
        execution_token=None,
        lease_expires_at=None,
    )
    assert {
        k: v for k, v in after.items() if k not in {"daily_sessions", "quiz_generation_jobs"}
    } == {k: v for k, v in before.items() if k not in {"daily_sessions", "quiz_generation_jobs"}}
    with pytest.raises(QuizStorageError, match="SESSION_CLOSED"):
        finish(p)
    with Session(p.engine) as session, session.begin():
        assert claim_generation(session, p.job_id) is None
    assert database_state(p.engine) == after


def test_partial_keeps_success_and_excludes_only_exhausted_slot(finishing):
    p = finishing
    add_second_slot(p)
    invoke(p, client(p), slot_nos=(1, 2))
    for _ in range(2):
        p.request_id, p.attempt_id = uuid4(), uuid4()
        invoke(p, client(p, items=[]), slot_nos=(2,))
    before = database_state(p.engine)
    result = finish(p)
    after = database_state(p.engine)
    assert result.generation_status == "PARTIAL" and len(result.item_ids) == 1
    assert after["daily_sessions"][0]["status"] == "READY"
    assert sorted((s["slot_no"], s["status"]) for s in after["quiz_slots"]) == [
        (1, "VALIDATED"),
        (2, "EXCLUDED"),
    ]
    for table in ("quiz_items", "quiz_item_claims", "generation_requests", "generation_attempts"):
        assert after[table] == before[table]


def test_all_distinct_slots_are_published_together_in_slot_order(finishing):
    p = finishing
    add_second_slot(p)
    second = generated_item(2)
    second["question"] = "다른 개발용 질문입니다."
    called = invoke(p, client(p, items=[generated_item(), second]), slot_nos=(1, 2))
    result = finish(p)
    assert result.generation_status == "READY" and result.item_ids == called.item_ids
    assert len(result.item_ids) == 2


@pytest.mark.parametrize(
    "ledger",
    [
        "missing",
        "unstarted",
        "started",
        "failed",
        "quality_failure",
        "different_item",
        "reclaimed_started",
    ],
)
def test_validated_draft_requires_matching_success_in_latest_request_attempt(finishing, ledger):
    p = finishing
    if ledger in {"failed", "quality_failure"}:
        invoke(
            p,
            client(p, error=LearningLlmError("PERMANENT_ERROR"))
            if ledger == "failed"
            else client(p, items=[]),
        )
    elif ledger == "unstarted":
        with Session(p.engine) as session, session.begin():
            register_generation_request(session, p.claim, p.request_id, (1,))
    elif ledger != "missing":
        quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1,))
        if ledger == "different_item":
            value = validate_slot_item(
                p.plan.slots[0], p.output | {"question": "원장에만 있는 다른 질문입니다."}
            )
            with Session(p.engine) as session, session.begin():
                finish_generation_attempt(
                    session,
                    p.claim,
                    p.attempt_id,
                    GenerationResult(items=(value,), failures=(), usage=None),
                )
    with Session(p.engine) as session, session.begin():
        store_generated_item(
            session,
            p.job_id,
            1,
            p.output,
            execution_token=p.claim.execution_token,
            recovery_epoch=p.claim.recovery_epoch,
        )
    if ledger == "reclaimed_started":
        p.now += timedelta(seconds=61)
        with Session(p.engine) as session, session.begin():
            p.claim = claim_generation(session, p.job_id)
    before = database_state(p.engine)
    code = "GENERATION_NOT_COMPLETE" if ledger == "started" else "GENERATION_DRAFT_PENDING"
    with pytest.raises(QuizStorageError, match=code):
        finish(p)
    assert database_state(p.engine) == before


def test_responded_retry_can_finish_while_old_unknown_started_history_is_preserved(finishing):
    p = finishing
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1,))
    p.now += timedelta(seconds=61)
    with Session(p.engine) as session, session.begin():
        p.claim = claim_generation(session, p.job_id)
    p.attempt_id = uuid4()
    invoke(p, client(p))
    before = database_state(p.engine)
    assert finish(p).generation_status == "READY"
    assert database_state(p.engine)["generation_attempts"] == before["generation_attempts"]
    assert sorted(a["status"] for a in before["generation_attempts"]) == ["RESPONDED", "STARTED"]


def test_exhaustion_with_no_item_closes_failed_without_publication(finishing):
    p = finishing
    invoke(p, client(p, error=LearningLlmError("PERMANENT_ERROR")))
    before = database_state(p.engine)
    result = finish(p)
    after = database_state(p.engine)
    assert result.generation_status == "FAILED" and result.closed_reason == "GENERATION_EXHAUSTED"
    assert not result.item_ids
    assert after["daily_sessions"][0] == before["daily_sessions"][0] | dict(
        status="FAILED",
        generation_status="FAILED",
        closed_at=p.now,
        closed_reason="GENERATION_EXHAUSTED",
    )
    assert after["quiz_slots"][0]["status"] == "EXCLUDED"
    assert after["generation_attempts"] == before["generation_attempts"]


@pytest.mark.parametrize("has_item", [False, True])
def test_remaining_work_is_not_ended_early_but_closes_when_no_call_window_remains(
    finishing, has_item
):
    p = finishing
    add_second_slot(p)
    if has_item:
        invoke(p, client(p), slot_nos=(1, 2))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_NOT_COMPLETE"):
        finish(p)
    assert database_state(p.engine) == before
    with Session(p.engine) as session:
        deadline = session.get(DailySession, p.daily_id).deadline_at
    p.now = deadline - timedelta(seconds=20)
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(lease_expires_at=deadline))
    result = finish(p)
    after = database_state(p.engine)
    assert result.generation_status == ("PARTIAL" if has_item else "FAILED")
    assert result.closed_reason == (None if has_item else "GENERATION_DEADLINE")
    assert after["generation_attempts"] == before["generation_attempts"]


def test_current_started_call_cannot_be_finalized_even_near_deadline(finishing):
    p = finishing
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1,))
    with Session(p.engine) as session:
        deadline = session.get(DailySession, p.daily_id).deadline_at
    p.now = deadline - timedelta(seconds=1)
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(lease_expires_at=deadline))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_NOT_COMPLETE"):
        finish(p)
    assert database_state(p.engine) == before
    p.now = deadline
    assert expire(p).generation_status == "EXPIRED"
    assert database_state(p.engine)["generation_attempts"] == before["generation_attempts"]


@pytest.mark.parametrize("has_item", [False, True])
def test_retry_after_beyond_deadline_ends_without_another_call(finishing, has_item):
    p = finishing
    add_second_slot(p)
    with Session(p.engine) as session:
        deadline = session.get(DailySession, p.daily_id).deadline_at
    p.now = deadline - timedelta(seconds=60)
    with p.engine.begin() as connection:
        connection.execute(update(QuizGenerationJob).values(lease_expires_at=deadline))
    if has_item:
        invoke(p, client(p), slot_nos=(1, 2))
        p.request_id, p.attempt_id = uuid4(), uuid4()
    invoke(
        p,
        client(p, error=LearningLlmError("RATE_LIMITED", retry_after_seconds=120)),
        slot_nos=(2,) if has_item else (1, 2),
    )
    before = database_state(p.engine)
    assert finish(p).generation_status == ("PARTIAL" if has_item else "FAILED")
    assert database_state(p.engine)["generation_attempts"] == before["generation_attempts"]


def test_duplicate_drafts_are_held_without_rewriting_successful_ledger(finishing):
    p = finishing
    add_second_slot(p)
    quiz_generation_service._prepare(p.engine, p.claim, p.request_id, p.attempt_id, (1, 2))
    with Session(p.engine) as session, session.begin():
        values = tuple(
            validate_slot_item(slot, generated_item(slot.slot_no)) for slot in p.plan.slots
        )
        finish_generation_attempt(
            session,
            p.claim,
            p.attempt_id,
            GenerationResult(items=values, failures=(), usage=None),
        )
        for value in values:
            store_generated_item(
                session,
                p.job_id,
                value.slot_no,
                value,
                execution_token=p.claim.execution_token,
                recovery_epoch=p.claim.recovery_epoch,
            )
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_QUALITY_PENDING"):
        finish(p)
    assert database_state(p.engine) == before


def add_history(p, age, *, published=True, invalidated=False):
    before = database_state(p.engine)
    source_slot = next(
        s
        for s in before["quiz_slots"]
        if s["generation_job_id"] == p.job_id and s["slot_no"] == p.plan.slots[0].slot_no
    )
    source_item = next((i for i in before["quiz_items"] if i["slot_id"] == source_slot["id"]), None)
    at = p.now - age
    day, deadline = session_window(at)
    daily_id, job_id, slot_id, item_id = (uuid4() for _ in range(4))
    with p.engine.begin() as connection:
        connection.execute(
            insert(DailySession).values(
                id=daily_id,
                session_date=day,
                deadline_at=deadline,
                planned_count=1,
                status="READY" if published else "PLANNED",
                generation_status="READY" if published else "QUEUED",
                published_at=at if published else None,
            )
        )
        connection.execute(
            insert(QuizGenerationJob).values(
                id=job_id,
                session_id=daily_id,
                status="SUCCEEDED" if published else "QUEUED",
                input_snapshot=p.plan.model_copy(
                    update={"selected_at": at, "slots": (p.plan.slots[0],)}
                ).model_dump(mode="json"),
            )
        )
        connection.execute(
            insert(QuizSlot).values(
                source_slot
                | dict(
                    id=slot_id,
                    generation_job_id=job_id,
                    status="VALIDATED",
                )
            )
        )
        connection.execute(
            insert(QuizItem).values(
                (
                    source_item
                    if source_item is not None
                    else dict(
                        version=1,
                        format=p.output["format"],
                        estimated_b=p.plan.slots[0].item_estimated_b,
                        data=p.output,
                        parameters_snapshot=p.plan.parameters.model_dump(mode="json"),
                    )
                )
                | dict(
                    id=item_id,
                    slot_id=slot_id,
                    invalidated_at=at if invalidated else None,
                    invalidation_reason="fixture" if invalidated else None,
                )
            )
        )


@pytest.mark.parametrize("has_drafts", [False, True])
def test_history_fixture_matches_plan_slot_and_item_regardless_of_row_order(
    finishing, monkeypatch, has_drafts
):
    p = finishing
    add_second_slot(p)
    if has_drafts:
        invoke(
            p,
            client(
                p,
                items=[generated_item(), generated_item(2, question="다른 개발용 질문입니다.")],
            ),
            slot_nos=(1, 2),
        )
    read_state = database_state

    def reordered(engine):
        state = read_state(engine)
        state["quiz_slots"].sort(key=lambda s: s["slot_no"], reverse=True)
        state["quiz_items"].sort(key=lambda i: i["data"]["slot_no"], reverse=True)
        return state

    monkeypatch.setattr(f"{__name__}.database_state", reordered)
    add_history(p, timedelta(days=1))
    after = read_state(p.engine)
    history_job = next(j for j in after["quiz_generation_jobs"] if j["id"] != p.job_id)
    history_slot = next(
        s for s in after["quiz_slots"] if s["generation_job_id"] == history_job["id"]
    )
    history_item = next(i for i in after["quiz_items"] if i["slot_id"] == history_slot["id"])
    assert history_slot["slot_no"] == 1
    assert history_job["input_snapshot"]["slots"] == [history_slot["input_snapshot"]]
    assert history_item["data"] == p.output


@pytest.mark.parametrize(
    "age,blocked",
    [
        (timedelta(days=29), True),
        (timedelta(days=30) - timedelta(microseconds=1), True),
        (timedelta(days=30), False),
        (timedelta(days=31), False),
    ],
)
def test_last_publication_thirty_day_boundary_is_independent_of_answers(finishing, age, blocked):
    p = finishing
    invoke(p, client(p))
    add_history(p, age)
    before = database_state(p.engine)
    if blocked:
        with pytest.raises(QuizStorageError, match="GENERATION_QUALITY_PENDING"):
            finish(p)
        assert database_state(p.engine) == before
    else:
        assert finish(p).generation_status == "READY"


@pytest.mark.parametrize("published,invalidated", [(False, False), (True, True)])
def test_private_history_is_not_exposure_but_invalidated_public_history_still_is(
    finishing,
    published,
    invalidated,
):
    p = finishing
    invoke(p, client(p))
    add_history(p, timedelta(days=1), published=published, invalidated=invalidated)
    if published:
        with pytest.raises(QuizStorageError, match="GENERATION_QUALITY_PENDING"):
            finish(p)
    else:
        assert finish(p).generation_status == "READY"


@pytest.mark.parametrize("change", ["disabled", "syncing", "withdrawn", "reverified"])
def test_current_claims_hold_publication_and_import_invalidates_permanent_facts(finishing, change):
    p = finishing
    invoke(p, client(p))
    if change in {"disabled", "syncing"}:
        with Session(p.engine) as session, session.begin():
            if change == "disabled":
                update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
            else:
                start_import(session, "knowledge-r43")
    else:
        value = current_document(p)
        value["claims"][1]["verification"].update(
            revision=2,
            status="CONTRADICTED" if change == "withdrawn" else "VERIFIED",
            record_id="verification:demo:updated:2",
        )
        apply(p.engine, value)
    before = database_state(p.engine)
    if change == "reverified":
        assert finish(p).generation_status == "READY"
        assert database_state(p.engine)["quiz_item_claims"] == before["quiz_item_claims"]
    else:
        assert all(
            (item["invalidated_at"] is not None) == (change == "withdrawn")
            for item in before["quiz_items"]
        )
        with pytest.raises(
            QuizStorageError,
            match=(
                "GENERATION_DRAFT_PENDING"
                if change == "withdrawn"
                else "GENERATION_KNOWLEDGE_PENDING"
            ),
        ):
            finish(p)
        assert database_state(p.engine) == before


@pytest.mark.parametrize("change", ["missing_claim", "claim_snapshot", "parameters", "invalidated"])
def test_incomplete_or_mismatched_drafts_cannot_be_published(finishing, change):
    p = finishing
    invoke(p, client(p))
    with p.engine.begin() as connection:
        if change == "missing_claim":
            connection.execute(
                delete(QuizItemClaim).where(QuizItemClaim.claim_id == "claim:demo:also-required")
            )
        elif change == "claim_snapshot":
            claim = connection.execute(select(QuizItemClaim.__table__)).mappings().first()
            altered = claim["claim_snapshot"] | dict(blocking_issue_refs=["issue:fake"])
            connection.execute(
                update(QuizItemClaim)
                .where(
                    QuizItemClaim.item_id == claim["item_id"],
                    QuizItemClaim.claim_id == claim["claim_id"],
                )
                .values(claim_snapshot=altered)
            )
        elif change == "parameters":
            connection.execute(update(QuizItem).values(estimated_b=2))
        else:
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="fixture")
            )
    before = database_state(p.engine)
    with pytest.raises(
        QuizStorageError, match="ITEM_SNAPSHOT_INVALID|ITEM_CONFLICT|GENERATION_DRAFT_PENDING"
    ):
        finish(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("change", ["date", "lease", "epoch", "pending", "restore"])
def test_execution_boundaries_preserve_unpublished_originals(finishing, change):
    p = finishing
    invoke(p, client(p))
    if change in {"date", "lease"}:
        p.now += timedelta(days=1) if change == "date" else timedelta(seconds=61)
    elif change == "restore":
        prepare_restore(p.engine)
    else:
        with p.engine.begin() as connection:
            connection.execute(
                update(LearningControl).values(
                    **(
                        {"recovery_epoch": uuid4()}
                        if change == "epoch"
                        else {"projection_rebuild_required": True}
                    )
                )
            )
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError):
        finish(p)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("phase", ["slot", "daily", "job", "commit", "date", "lease", "gate"])
def test_publication_write_failures_roll_back_both_statuses_and_exclusions(
    finishing, monkeypatch, phase
):
    p = finishing
    add_second_slot(p)
    invoke(p, client(p))
    p.request_id, p.attempt_id = uuid4(), uuid4()
    invoke(p, client(p, error=LearningLlmError("PERMANENT_ERROR")), slot_nos=(2,))
    before = database_state(p.engine)
    assert sorted((s["slot_no"], s["status"]) for s in before["quiz_slots"]) == [
        (1, "VALIDATED"),
        (2, "GENERATING"),
    ]
    reached = []
    excluded = []
    prefix = {
        "slot": "UPDATE quiz_slots",
        "daily": "UPDATE daily_sessions",
        "job": "UPDATE quiz_generation_jobs",
    }

    def writing(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith(prefix.get(phase, "never")):
            reached.append(True)
            raise RuntimeError("injected finalization failure")

    def wrote(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE quiz_slots"):
            excluded.append(cursor.rowcount)
        if phase in {"date", "lease"} and statement.startswith("UPDATE daily_sessions"):
            reached.append(True)
            p.now += timedelta(days=1) if phase == "date" else timedelta(seconds=61)

    def committing(connection):
        reached.append(True)
        raise RuntimeError("injected commit failure")

    original, gates = finalization._check_current_knowledge, []

    def gate(*args):
        original(*args)
        gates.append(True)
        if len(gates) == 2:
            reached.append(True)
            raise QuizStorageError("GENERATION_KNOWLEDGE_PENDING")

    event.listen(p.engine, "before_cursor_execute", writing)
    event.listen(p.engine, "after_cursor_execute", wrote)
    if phase == "commit":
        event.listen(p.engine, "commit", committing)
    if phase == "gate":
        monkeypatch.setattr(finalization, "_check_current_knowledge", gate)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            finish(p)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", writing)
        event.remove(p.engine, "after_cursor_execute", wrote)
        if phase == "commit":
            event.remove(p.engine, "commit", committing)
    assert excluded == ([] if phase == "slot" else [1])
    assert database_state(p.engine) == before


@pytest.mark.parametrize("rollback", [False, True])
def test_concurrent_finalization_observes_first_commit_or_rollback(finishing, rollback):
    p = finishing
    invoke(p, client(p))
    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = finalize_generation(session, p.claim)
            future = pool.submit(finish, p)
            waiting = False
            deadline = monotonic() + 5
            while monotonic() < deadline:
                with p.engine.connect() as connection:
                    waiting = connection.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND wait_event_type='Lock')"
                        )
                    )
                if waiting:
                    break
                assert not future.done()
                sleep(0.01)
            assert waiting
            if rollback:
                session.rollback()
        if rollback:
            assert future.result(timeout=10) == first
        else:
            with pytest.raises(QuizStorageError, match="SESSION_CLOSED"):
                future.result(timeout=10)
    after = database_state(p.engine)
    assert after["daily_sessions"][0]["generation_status"] == "READY"
    assert len(after["generation_attempts"]) == 1


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "RETRY_WAIT", "BLOCKED_BY_BUDGET"])
def test_expiry_preserves_drafts_requests_and_next_time_and_never_reopens(finishing, status):
    p = finishing
    invoke(p, client(p))
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizGenerationJob).values(
                status=status,
                execution_token=p.claim.execution_token if status == "RUNNING" else None,
                lease_expires_at=p.now + timedelta(seconds=60) if status == "RUNNING" else None,
            )
        )
        connection.execute(update(DailySession).values(generation_status=status))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="GENERATION_NOT_EXPIRED"):
        expire(p)
    p.now = before["daily_sessions"][0]["deadline_at"]
    assert expire(p).generation_status == "EXPIRED"
    after = database_state(p.engine)
    assert after["daily_sessions"][0] == before["daily_sessions"][0] | dict(
        status="ABANDONED",
        generation_status="EXPIRED",
        closed_at=p.now,
        closed_reason="GENERATION_EXPIRED",
    )
    assert after["quiz_generation_jobs"][0] == before["quiz_generation_jobs"][0] | dict(
        status="EXPIRED",
        execution_token=None,
        lease_expires_at=None,
    )
    for table in (
        "quiz_slots",
        "quiz_items",
        "quiz_item_claims",
        "generation_requests",
        "generation_request_slots",
        "generation_attempts",
    ):
        assert after[table] == before[table]
    with pytest.raises(QuizStorageError, match="SESSION_CLOSED"):
        expire(p)
    assert database_state(p.engine) == after


def test_restore_preserves_finalized_session_and_never_requeues_job(finishing):
    p = finishing
    invoke(p, client(p))
    finish(p)
    before = database_state(p.engine)
    prepare_restore(p.engine)
    after = database_state(p.engine)
    assert_prepared_preserves_data(before, after)
    assert after["quiz_generation_jobs"] == before["quiz_generation_jobs"]
    assert after["daily_sessions"] == before["daily_sessions"]


@pytest.mark.parametrize("phase", ["job", "daily", "commit"])
def test_expiry_write_failures_roll_back_every_change(finishing, phase):
    p = finishing
    invoke(p, client(p))
    before = database_state(p.engine)
    p.now = before["daily_sessions"][0]["deadline_at"]
    reached = []

    def write(conn, cursor, statement, parameters, context, executemany):
        prefix = "UPDATE quiz_generation_jobs" if phase == "job" else "UPDATE daily_sessions"
        if phase != "commit" and statement.startswith(prefix):
            reached.append(True)
            raise RuntimeError("injected expiry failure")

    def commit(connection):
        reached.append(True)
        raise RuntimeError("injected expiry commit failure")

    event.listen(p.engine, "before_cursor_execute", write)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    try:
        with pytest.raises(RuntimeError):
            expire(p)
        assert reached
    finally:
        event.remove(p.engine, "before_cursor_execute", write)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("change", ["published", "restore", "epoch", "pending"])
def test_expiry_never_bypasses_closed_recovery_or_learning_boundaries(finishing, change):
    p = finishing
    invoke(p, client(p))
    if change == "published":
        finish(p)
    elif change == "restore":
        prepare_restore(p.engine)
    else:
        with p.engine.begin() as connection:
            connection.execute(
                update(LearningControl).values(
                    **(
                        {"recovery_epoch": uuid4()}
                        if change == "epoch"
                        else {"projection_rebuild_required": True}
                    )
                )
            )
    before = database_state(p.engine)
    p.now = before["daily_sessions"][0]["deadline_at"]
    with pytest.raises(QuizStorageError):
        expire(p)
    assert database_state(p.engine) == before
