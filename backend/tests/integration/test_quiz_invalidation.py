import json
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import timedelta
from hashlib import sha256
from threading import Event
from uuid import uuid4

import pytest
from knowledge_helpers import publish
from sqlalchemy import event, func, insert, select, update
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, begin, document_for, parsed
from test_learning_event_storage import wait_for_control
from test_quiz_grading_storage import case as case
from test_quiz_item_storage import prepared as prepared
from test_quiz_outcome_storage import grade, mcq
from test_quiz_outcome_storage import running as running
from test_quiz_response_input import submission
from test_quiz_response_storage import accept
from test_quiz_response_storage import public_item as public_item

from personal_learning_app import quiz_invalidation, quiz_outcome_storage, quiz_response_storage
from personal_learning_app.api import knowledge as knowledge_api
from personal_learning_app.auth import AuthError
from personal_learning_app.knowledge_imports import (
    KnowledgeImportError,
    finish_import,
    update_scope,
)
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning_models import (
    DailySession,
    GradingJob,
    GradingOutcome,
    LearningControl,
    LearningEvent,
    LearningReplayJob,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.learning_replay_publication import (
    calculate_learning_replay,
    publish_learning_replay,
)
from personal_learning_app.learning_replay_storage import claim_learning_replay
from personal_learning_app.quiz_knowledge import item_knowledge_use
from personal_learning_app.quiz_progress import abandoned_at_deadline
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


def next_document(p, revision=43):
    document = document_for(revision=revision)
    document["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    document["claims"] = [c.claim.model_dump(mode="json") for c in p.plan.slots[0].claims]
    return document


def changed(p, kind, revision=43):
    document = next_document(p, revision)
    core = document["claims"][-1]  # 출처로 인용되지 않은 필수 Claim도 의존성입니다.
    if kind == "remove":
        document["claims"].pop()
    elif kind == "inactive":
        core["active"] = False
    elif kind == "block":
        core["blocking_issue_refs"] = ["issue:demo:withdrawn"]
    elif kind == "hash":
        core["statement"] += " 변경된 사실입니다."
        digest = sha256(
            json.dumps(
                {k: core[k] for k in ("concept_id", "statement", "qualifiers")},
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        core["claim_content_hash"] = core["study"]["claim_content_hash"] = digest
        core["verification"].update(claim_content_hash=digest)
    elif kind in {"UNVERIFIED", "CONTRADICTED", "NEEDS_REVIEW", "OUTDATED"}:
        core["verification"]["status"] = kind
    elif kind == "concept_removed":
        document["claims"] = []
        document["concepts"] = []
    if kind == "hash" or kind in {"UNVERIFIED", "CONTRADICTED", "NEEDS_REVIEW", "OUTDATED"}:
        core["verification"].update(revision=2, record_id="verification:demo:withdrawn:2")
    return document


def use(p):
    with Session(p.engine.execution_options(isolation_level="REPEATABLE READ")) as session:
        return item_knowledge_use(session, p.item_id)


@pytest.mark.parametrize(
    "kind",
    [
        "hash",
        "remove",
        "inactive",
        "concept_removed",
        "block",
        "UNVERIFIED",
        "CONTRADICTED",
        "NEEDS_REVIEW",
        "OUTDATED",
    ],
)
def test_import_invalidates_all_fixed_dependencies_atomically(public_item, kind, monkeypatch):
    p = public_item
    monkeypatch.setattr(quiz_invalidation, "_now", lambda _: p.now)
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    result_id = mcq(p, submission())
    before = database_state(p.engine)
    document = changed(p, kind)
    result = apply(p.engine, document)
    after = database_state(p.engine)
    assert after["responses"] == before["responses"]
    assert after["grading_outcomes"] == before["grading_outcomes"]
    with Session(p.engine) as session:
        item = session.get(QuizItem, p.item_id)
        assert item.invalidated_at == p.now and item.invalidation_reason
        assert session.get(GradingOutcome, result_id).score == 1
        assert session.get(KnowledgeScope, "knowledge").current_import_id == result.import_id
        events = session.scalars(select(LearningEvent).order_by(LearningEvent.source_version)).all()
        assert [e.event_type for e in events] == ["GRADED", "EXCLUDED"]
        assert [e.source_version for e in events] == [1, 2]
        control = session.get(LearningControl, 1)
        assert control.source_version == 2 and control.projection_rebuild_required
        assert session.scalar(select(func.count()).select_from(LearningReplayJob)) == 1
    assert not use(p).available
    assert apply(p.engine, document).outcome == "NOOP"
    assert database_state(p.engine) == after
    with Session(p.engine) as session, session.begin():
        lease = claim_learning_replay(session, session.scalar(select(LearningReplayJob.id)))
    calculation = calculate_learning_replay(p.engine, lease)
    assert calculation.projection.units == calculation.projection.recipes == ()
    with Session(p.engine) as session, session.begin():
        publish_learning_replay(session, calculation)
    assert database_state(p.engine)["grading_outcomes"] == before["grading_outcomes"]


@pytest.mark.parametrize("kind", ["same", "title", "verification", "study", "objective"])
def test_import_preserves_effect_for_metadata_or_uncertain_context(public_item, kind, monkeypatch):
    p = public_item
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    mcq(p, submission())
    before = database_state(p.engine)
    document = next_document(p)
    if kind == "title":
        document["concepts"][0]["title"] += " (제목 수정)"
    if kind == "verification":
        document["claims"][-1]["verification"].update(
            revision=2, record_id="verification:demo:same-content:2"
        )
    if kind == "study":
        document["claims"][-1]["study"]["quiz_eligible"] = False
    if kind == "objective":
        document["concepts"][0]["learning_objectives"] = ["APPLY"]
    apply(p.engine, document)
    after = database_state(p.engine)
    for name in (
        "quiz_items",
        "responses",
        "grading_outcomes",
        "learning_events",
        "learning_control",
        "learning_replay_jobs",
        "daily_sessions",
    ):
        assert after[name] == before[name]
    assert use(p).available == (kind not in {"study", "objective"})


@pytest.mark.parametrize("change", ["same", "title"])
def test_unchanged_claims_do_not_read_or_lock_learning_history(public_item, change):
    p = public_item
    before = database_state(p.engine)
    document = next_document(p)
    if change == "title":
        document["concepts"][0]["title"] += " (새 제목)"
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if any(
            name in statement
            for name in (
                "learning_control",
                "quiz_items",
                "quiz_item_claims",
                "quiz_slots",
                "daily_sessions",
                "responses",
                "grading_jobs",
            )
        ):
            statements.append(statement)

    event.listen(p.engine, "before_cursor_execute", record)
    try:
        assert apply(p.engine, document).outcome == "APPLIED"
    finally:
        event.remove(p.engine, "before_cursor_execute", record)
    assert statements == []
    after = database_state(p.engine)
    for name in ("learning_control", "quiz_items", "quiz_slots", "daily_sessions", "responses"):
        assert after[name] == before[name]
    assert use(p).available


@pytest.mark.parametrize("condition", ["disabled", "syncing", "blocked", "expired"])
def test_temporary_gate_hides_item_and_rejects_new_answer_without_erasing(public_item, condition):
    p = public_item
    if condition == "expired":
        document = next_document(p)
        for core in document["claims"]:
            core["verification"].update(
                revision=2,
                record_id=f"verification:{core['claim_id']}:expired:2",
                valid_until=core["verification"]["checked_at"],
            )
        apply(p.engine, document)
    elif condition == "syncing":
        document = next_document(p)
        ticket = begin(p.engine, document["manifest_id"])
    else:
        with Session(p.engine) as session, session.begin():
            if condition == "disabled":
                update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
            else:
                session.execute(update(KnowledgeScope).values(sync_state="BLOCKED"))
    before = database_state(p.engine)
    status = use(p)
    assert not status.available and status.permanent_reason is None
    with pytest.raises(QuizStorageError, match="ITEM_KNOWLEDGE_PENDING"):
        accept(p, submission())
    assert database_state(p.engine) == before
    assert before["quiz_items"][0]["invalidated_at"] is None
    # 복구 후 새 문항 대신 같은 문항을 사용합니다.
    if condition != "expired":
        with Session(p.engine) as session, session.begin():
            if condition == "syncing":
                finish_import(session, ticket, parsed(ticket, document))
            else:
                session.execute(update(KnowledgeScope).values(enabled=True, sync_state="READY"))
        assert use(p).available
        accept(p, submission())


@pytest.mark.parametrize("prepared", [True], indirect=True)
def test_invalidation_cancels_pending_grading_and_rejects_late_result(running):
    p = running
    before = database_state(p.engine)
    apply(p.engine, changed(p, "block"))
    with Session(p.engine) as session:
        job = session.get(GradingJob, p.grading_id)
        assert job.status == "CANCELLED"
        assert job.execution_token is job.lease_expires_at is None
        result = session.scalar(select(GradingOutcome))
        assert result.status == "INVALIDATED" and result.score is None
        assert session.scalar(select(LearningEvent.event_type)) == "EXCLUDED"
    after = database_state(p.engine)
    assert after["responses"] == before["responses"]
    with pytest.raises(QuizStorageError):
        grade(p)
    assert database_state(p.engine) == after


def test_reverification_does_not_resurrect_item_or_old_effect(public_item, monkeypatch):
    p = public_item
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    value = submission()
    original = mcq(p, value)
    apply(p.engine, changed(p, "CONTRADICTED"))
    invalidated = database_state(p.engine)
    document = next_document(p, revision=44)
    document["claims"][-1]["verification"].update(
        revision=3, record_id="verification:demo:recovered:3"
    )
    apply(p.engine, document)
    after = database_state(p.engine)
    for name in (
        "quiz_items",
        "responses",
        "grading_outcomes",
        "learning_events",
        "learning_control",
    ):
        assert after[name] == invalidated[name]
    assert not use(p).available and mcq(p, value) == original


@pytest.mark.parametrize("phase", ["item", "event", "replay", "lease", "commit"])
def test_failure_rolls_back_head_item_effect_and_replay(public_item, monkeypatch, phase):
    p = public_item
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    mcq(p, submission())
    # 새 replay INSERT의 실패까지 검사하도록 기존 작업을 완료 상태로 둡니다.
    with p.engine.begin() as connection:
        connection.execute(
            update(LearningReplayJob).values(status="SUCCEEDED", target_source_version=1)
        )
    document = changed(p, "hash")
    ticket = begin(p.engine, document["manifest_id"])
    validated = parsed(ticket, document)
    before = database_state(p.engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        prefix = {
            "item": "UPDATE quiz_items",
            "event": "INSERT INTO learning_events",
            "replay": "INSERT INTO learning_replay_jobs",
        }.get(phase)
        if prefix and statement.startswith(prefix):
            raise RuntimeError("injected")
        if phase == "lease" and statement.startswith("INSERT INTO learning_events"):
            from personal_learning_app import knowledge_imports

            monkeypatch.setattr(knowledge_imports, "_clock", lambda _: ticket.expires_at)

    def commit(connection):
        raise RuntimeError("injected")

    event.listen(p.engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(p.engine, "commit", commit)
    try:
        with pytest.raises((RuntimeError, KnowledgeImportError)):
            with Session(p.engine) as session, session.begin():
                finish_import(session, ticket, validated)
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(p.engine, "commit", commit)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("submitted", [False, True])
def test_import_closes_previous_day_before_invalidation(public_item, submitted, monkeypatch):
    p = public_item
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    if submitted:
        mcq(p, submission())
    with p.engine.begin() as connection:
        daily = connection.execute(select(DailySession)).mappings().one()
    after_deadline = daily["deadline_at"] + timedelta(seconds=1)
    monkeypatch.setattr(quiz_invalidation, "_now", lambda _: after_deadline)
    apply(p.engine, changed(p, "block"))
    with Session(p.engine) as session:
        stored = session.get(DailySession, p.daily_id)
        assert abandoned_at_deadline(session, stored, after_deadline) == (not submitted)
        if not submitted:
            assert stored.status == "ABANDONED" and stored.closed_at == stored.deadline_at
            assert stored.closed_reason == "DATE_EXPIRED"
        assert session.get(QuizItem, p.item_id).invalidated_at == after_deadline
    apply(p.engine, next_document(p, revision=44))
    with Session(p.engine) as session:
        assert (session.get(DailySession, p.daily_id).status == "ABANDONED") == (not submitted)


def test_submission_waits_for_import_and_cannot_accept_withdrawn_item(public_item):
    p = public_item
    document = changed(p, "block")
    ticket = begin(p.engine, document["manifest_id"])
    validated = parsed(ticket, document)
    entered, release = Event(), Event()

    def finish():
        with Session(p.engine) as session, session.begin():
            finish_import(session, ticket, validated)
            entered.set()
            assert release.wait(timeout=10)

    with ThreadPoolExecutor(2) as pool:
        imported = pool.submit(finish)
        assert entered.wait(timeout=10)
        accepted = pool.submit(accept, p, submission())
        try:
            wait_for_control(p.engine, accepted, table="knowledge_vaults")
        finally:
            release.set()
        imported.result(timeout=10)
        with pytest.raises(QuizStorageError, match="ITEM_INVALIDATED"):
            accepted.result(timeout=10)
    with Session(p.engine) as session:
        assert session.scalar(select(func.count()).select_from(QuizResponse)) == 0
        assert session.get(LearningControl, 1).next_receipt_seq == 1


@pytest.mark.parametrize("auth_failure", [False, True])
def test_api_import_keeps_invalidation_atomic_and_reports_replay(
    signed_in, public_item, monkeypatch, auth_failure
):
    p = public_item
    monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _: p.now)
    mcq(p, submission())
    before = database_state(p.engine)
    publish(signed_in, changed(p, "hash"))
    original_auth = knowledge_api._import_auth
    calls = []

    def authenticate(*args):
        calls.append(1)
        original_auth(*args)
        if auth_failure and len(calls) == 4:
            raise AuthError(401, "AUTH_REQUIRED", "인증을 확인해 주세요.")

    monkeypatch.setattr(knowledge_api, "_import_auth", authenticate)
    response = signed_in.post("/api/v1/knowledge/imports", json={"manifest_id": "knowledge-r43"})
    after = database_state(p.engine)
    assert after["responses"] == before["responses"]
    assert after["grading_outcomes"] == before["grading_outcomes"]
    if auth_failure:
        assert response.status_code == 401
        for name in ("quiz_items", "learning_events", "learning_control", "learning_replay_jobs"):
            assert after[name] == before[name]
        assert (
            after["knowledge_scopes"][0]["current_import_id"]
            == before["knowledge_scopes"][0]["current_import_id"]
        )
        assert after["knowledge_scopes"][0]["sync_state"] == "SYNCING"
    else:
        assert response.status_code == 201, response.text
        assert response.json()["follow_up_status"] == "LEARNING_REPLAY_PENDING"
        path = "/api/v1/knowledge/imports/" + response.json()["import_id"]
        assert signed_in.get(path).json()["follow_up_status"] == "LEARNING_REPLAY_PENDING"
        with Session(p.engine) as session, session.begin():
            lease = claim_learning_replay(session, session.scalar(select(LearningReplayJob.id)))
        calculation = calculate_learning_replay(p.engine, lease)
        with Session(p.engine) as session, session.begin():
            publish_learning_replay(session, calculation)
        assert signed_in.get(path).json()["follow_up_status"] == "NOT_REQUIRED"


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_midnight_required_items_use_first_invalidation_time(public_item, offset):
    p = public_item
    with Session(p.engine) as session:
        deadline = session.get(DailySession, p.daily_id).deadline_at
    with p.engine.begin() as connection:
        connection.execute(
            update(QuizItem).values(
                invalidated_at=deadline + timedelta(microseconds=offset),
                invalidation_reason="WITHDRAWN",
            )
        )
    before = database_state(p.engine)
    with Session(p.engine) as session:
        daily = session.get(DailySession, p.daily_id)
        assert not abandoned_at_deadline(session, daily, deadline - timedelta(microseconds=1))
        assert abandoned_at_deadline(session, daily, deadline) == (offset >= 0)
    assert database_state(p.engine) == before


def test_read_snapshot_does_not_mix_pre_import_item_with_new_claims(public_item):
    p = public_item
    before = database_state(p.engine)
    with Session(p.engine.execution_options(isolation_level="REPEATABLE READ")) as session:
        assert item_knowledge_use(session, p.item_id).available
        assert database_state(p.engine) == before
        apply(p.engine, changed(p, "block"))
        assert item_knowledge_use(session, p.item_id).available
    assert not use(p).available


def test_midnight_read_does_not_flush_caller_changes(public_item):
    p = public_item
    before = database_state(p.engine)
    with Session(p.engine) as session:
        daily = session.get(DailySession, p.daily_id)
        session.add(QuizResponse())
        assert abandoned_at_deadline(session, daily, daily.deadline_at)
        assert len(session.new) == 1
        item = session.get(QuizItem, p.item_id, execution_options={"autoflush": False})
        item.invalidated_at, item.invalidation_reason = daily.deadline_at, "CALLER_CHANGE"
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            abandoned_at_deadline(session, daily, daily.deadline_at)
        assert item.invalidated_at == daily.deadline_at and item in session.dirty
    assert database_state(p.engine) == before


@pytest.mark.parametrize("prepared", [True], indirect=True)
def test_import_during_recovery_excludes_effect_without_resuming_jobs(running):
    p = running
    prepare_restore(p.engine)
    document = changed(p, "CONTRADICTED")
    apply(p.engine, document)
    with Session(p.engine) as session:
        assert session.get(LearningControl, 1).recovery_required
        assert session.get(GradingJob, p.grading_id).status == "CANCELLED"
        replay = session.scalar(select(LearningReplayJob))
        assert replay.status == "BLOCKED_BY_RECOVERY" and replay.execution_token is None
        assert session.scalar(select(GradingOutcome.status)) == "INVALIDATED"
        assert session.scalar(select(LearningEvent.event_type)) == "EXCLUDED"


def test_multiple_sessions_share_one_replay_and_partial_failure_rolls_back_all(
    public_item, monkeypatch
):
    p = public_item
    other = copy(p)
    other.daily_id, other.job_id, other.slot_id, other.item_id = [uuid4() for _ in range(4)]
    other.now = p.now - timedelta(days=1)
    # 동일 Claim에 의존하는 전날 공개 문항 fixture를 만듭니다. 실행 이력은 생성하지 않습니다.
    with Session(p.engine) as session, session.begin():
        daily = session.get(DailySession, p.daily_id)
        for model, identifier, overrides in (
            (
                DailySession,
                p.daily_id,
                dict(
                    id=other.daily_id,
                    session_date=daily.session_date - timedelta(days=1),
                    deadline_at=daily.deadline_at - timedelta(days=1),
                    published_at=other.now,
                ),
            ),
            (
                QuizGenerationJob,
                p.job_id,
                dict(
                    id=other.job_id,
                    session_id=other.daily_id,
                    status="SUCCEEDED",
                    execution_token=None,
                    lease_expires_at=None,
                    input_snapshot=p.plan.model_copy(update={"selected_at": other.now}).model_dump(
                        mode="json"
                    ),
                ),
            ),
            (QuizSlot, p.slot_id, dict(id=other.slot_id, generation_job_id=other.job_id)),
            (QuizItem, p.item_id, dict(id=other.item_id, slot_id=other.slot_id)),
        ):
            original = session.get(model, identifier)
            values = {
                column.name: getattr(original, column.name) for column in model.__table__.columns
            }
            session.execute(insert(model).values(values | overrides))
        for dependency in session.scalars(
            select(QuizItemClaim).where(QuizItemClaim.item_id == p.item_id)
        ):
            values = {
                column.name: getattr(dependency, column.name)
                for column in QuizItemClaim.__table__.columns
            }
            session.execute(insert(QuizItemClaim).values(values | {"item_id": other.item_id}))
    for current in (other, p):
        monkeypatch.setattr(quiz_outcome_storage, "_now", lambda _, current=current: current.now)
        monkeypatch.setattr(quiz_response_storage, "_now", lambda _, current=current: current.now)
        mcq(current, submission())
    document = changed(p, "hash")
    ticket = begin(p.engine, document["manifest_id"])
    validated = parsed(ticket, document)
    before = database_state(p.engine)
    writes = []

    def fail_second(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE quiz_items"):
            writes.append(1)
            if len(writes) == 2:
                raise RuntimeError("second item")

    event.listen(p.engine, "before_cursor_execute", fail_second)
    try:
        with pytest.raises(RuntimeError, match="second item"):
            with Session(p.engine) as session, session.begin():
                finish_import(session, ticket, validated)
    finally:
        event.remove(p.engine, "before_cursor_execute", fail_second)
    assert len(writes) == 2 and database_state(p.engine) == before
    queries = []

    def record_gate(connection, cursor, statement, parameters, context, executemany):
        if (
            statement.startswith("SELECT")
            and "knowledge_scopes" in statement
            and "knowledge_claim_versions" in statement
        ):
            queries.append(statement)

    event.listen(p.engine, "before_cursor_execute", record_gate)
    try:
        with Session(p.engine) as session, session.begin():
            finish_import(session, ticket, validated)
    finally:
        event.remove(p.engine, "before_cursor_execute", record_gate)
    assert len(queries) == len(p.plan.slots[0].claims)
    after = database_state(p.engine)
    assert [e["event_type"] for e in after["learning_events"]].count("EXCLUDED") == 2
    assert after["learning_control"][0]["source_version"] == 4
    assert len(after["learning_replay_jobs"]) == 1
    assert all(item["invalidated_at"] is not None for item in after["quiz_items"])
    assert after["responses"] == before["responses"]
    assert after["grading_outcomes"] == before["grading_outcomes"]
