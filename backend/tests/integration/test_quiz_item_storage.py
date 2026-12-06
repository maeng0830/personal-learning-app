import copy
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from learning_llm_helpers import generated_item
from quiz_helpers import generation_plan
from sqlalchemy import delete, event, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_knowledge_storage import apply, document_for, register

from personal_learning_app import quiz_item_storage as storage
from personal_learning_app import quiz_storage
from personal_learning_app.knowledge import Claim
from personal_learning_app.knowledge_imports import update_scope
from personal_learning_app.learning_models import (
    Base,
    DailySession,
    LearningControl,
    QuizGenerationJob,
    QuizItem,
    QuizItemClaim,
    QuizSlot,
)
from personal_learning_app.quiz import session_window
from personal_learning_app.quiz_item_storage import (
    ensure_generation_slots,
    get_generation_slots,
    get_quiz_item,
    store_generated_item,
)
from personal_learning_app.quiz_storage import QuizStorageError, register_today_generation
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def prepared(request, migrated_engine, monkeypatch):
    engine = migrated_engine
    register(engine)
    value = document_for()
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    extra = copy.deepcopy(value["claims"][0])
    extra["claim_id"] = "claim:demo:also-required"
    extra["verification"]["record_id"] = "verification:demo:also-required:1"
    extra["verification"]["evidence"][0]["evidence_id"] = "evidence:demo:also-required:1"
    value["claims"].append(extra)
    imported = apply(engine, value)
    with Session(engine) as session:
        now = session_window(session.scalar(select(func.clock_timestamp())))[1] - timedelta(
            hours=12
        )
    monkeypatch.setattr(quiz_storage, "_now", lambda _: now)
    monkeypatch.setattr(storage, "_now", lambda _: now)
    subjective = getattr(request, "param", False)
    plan = generation_plan(
        now,
        import_id=imported.import_id,
        subjective=subjective,
        claims=tuple(Claim.model_validate(c) for c in value["claims"]),
    )
    token = uuid4()
    with Session(engine) as session, session.begin():
        registered = register_today_generation(session, plan)
        job_id, daily_id = registered.job.id, registered.session.id
        slots = ensure_generation_slots(session, job_id)
        slot_id = slots[0].id
        session.execute(
            update(QuizGenerationJob)
            .where(QuizGenerationJob.id == job_id)
            .values(
                status="RUNNING", execution_token=token, lease_expires_at=now + timedelta(minutes=5)
            )
        )
        session.execute(
            update(DailySession)
            .where(DailySession.id == daily_id)
            .values(generation_status="RUNNING")
        )
    return SimpleNamespace(
        engine=engine,
        plan=plan,
        job_id=job_id,
        daily_id=daily_id,
        slot_id=slot_id,
        token=token,
        now=now,
        output=generated_item(subjective=subjective),
    )


def save(p, value=None, **overrides):
    with Session(p.engine) as session, session.begin():
        result = store_generated_item(
            session,
            p.job_id,
            1,
            p.output if value is None else value,
            **(dict(execution_token=p.token, recovery_epoch=None) | overrides),
        )
        return result.item.id


def existing_generation_state(engine):
    with engine.connect() as connection:
        return {
            name: [
                dict(row)
                for row in connection.execute(
                    select(
                        *[
                            column
                            for column in Base.metadata.tables[name].c
                            if column.name
                            not in {
                                "next_receipt_seq",
                                "source_version",
                                "published_source_version",
                            }
                        ]
                    )
                ).mappings()
            ]
            for name in ("learning_control", "daily_sessions", "quiz_generation_jobs")
        }


def test_migration_matches_metadata_and_preserves_existing_job(database_engine, migration_command):
    subprocess.run(
        migration_command[:-1] + ["0007_quiz_generation"], check=True, capture_output=True
    )
    with Session(database_engine) as session:
        now = session.scalar(select(func.clock_timestamp())).astimezone(UTC)
    token = uuid4()
    daily_id = uuid4()
    day, deadline = session_window(now)
    # 과거 스키마 fixture는 최신 저장 함수·추가된 전역 열에 의존하지 않습니다.
    with database_engine.begin() as connection:
        connection.execute(
            insert(DailySession).values(
                id=daily_id,
                session_date=day,
                deadline_at=deadline,
                generation_status="RUNNING",
                planned_count=1,
            )
        )
        connection.execute(
            insert(QuizGenerationJob).values(
                id=uuid4(),
                session_id=daily_id,
                status="RUNNING",
                execution_token=token,
                lease_expires_at=now + timedelta(minutes=5),
                recovery_epoch=uuid4(),
                input_snapshot=generation_plan(now).model_dump(mode="json"),
            )
        )
    with database_engine.begin() as connection:
        connection.execute(text("UPDATE learning_control SET projection_rebuild_required=true"))
    before_migration = existing_generation_state(database_engine)
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    assert existing_generation_state(database_engine) == before_migration
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        assert connection.execute(select(LearningControl.projection_rebuild_required)).scalar_one()
        assert connection.execute(select(QuizGenerationJob.execution_token)).scalar_one() == token
        for model in (QuizSlot, QuizItem, QuizItemClaim):
            assert connection.execute(select(func.count()).select_from(model)).scalar_one() == 0
    before = database_state(database_engine)
    subprocess.run(
        migration_command[:-2] + ["downgrade", "0007_quiz_generation"],
        check=True,
        capture_output=True,
    )
    subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(database_engine) == before


def test_migration_ddl_failure_rolls_back_all_new_tables(database_engine, migration_command):
    subprocess.run(
        migration_command[:-1] + ["0007_quiz_generation"], check=True, capture_output=True
    )
    with database_engine.begin() as connection:
        connection.execute(text("CREATE TABLE quiz_item_claims (marker integer)"))
    assert subprocess.run(migration_command, capture_output=True).returncode != 0
    with database_engine.connect() as connection:
        assert connection.execute(text("SELECT to_regclass('quiz_slots')")).scalar_one() is None
        assert connection.execute(text("SELECT to_regclass('quiz_items')")).scalar_one() is None
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0007_quiz_generation"
        )


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_save_preserves_full_inputs_and_unreferenced_claims_and_is_idempotent(prepared):
    p = prepared
    item_id = save(p)
    before = database_state(p.engine)
    assert save(p) == item_id
    with Session(p.engine) as session, session.begin():
        slots = ensure_generation_slots(session, p.job_id)
        result = get_quiz_item(session, item_id)
        assert slots[0].id == p.slot_id and slots[0].status == "VALIDATED"
        assert slots[0].input_snapshot == p.plan.slots[0].model_dump(mode="json")
        assert result.item.data == p.output and result.item.version == 1
        assert result.item.estimated_b == p.plan.slots[0].item_estimated_b
        assert result.item.parameters_snapshot == p.plan.parameters.model_dump(mode="json")
        assert len(result.claims) == 2 and len(p.output["claim_ids"]) == 1
        contexts = {c.claim.claim_id: c for c in p.plan.slots[0].claims}
        for row in result.claims:
            context = contexts[row.claim_id]
            assert row.import_id == context.import_id
            assert row.content_hash == context.claim.claim_content_hash
            assert row.verification_revision == context.claim.verification.revision
            assert row.claim_snapshot == context.claim.model_dump(mode="json")
        assert session.get(DailySession, p.daily_id).published_at is None
    assert database_state(p.engine) == before


def test_read_does_not_seed_or_flush_new_rows(prepared):
    p = prepared
    before = database_state(p.engine)
    with Session(p.engine) as session:
        session.add(QuizItem())
        assert get_generation_slots(session, uuid4()) == ()
        assert get_quiz_item(session, uuid4()) is None
        assert len(session.new) == 1
    assert database_state(p.engine) == before


@pytest.mark.parametrize("target", ["slot", "item", "claim"])
def test_read_and_lock_reject_unflushed_artifact_changes(prepared, target):
    p = prepared
    identifier = save(p)
    with Session(p.engine) as session, session.begin():
        result = get_quiz_item(session, identifier)
        if target == "slot":
            row, field, value = session.get(QuizSlot, p.slot_id), "status", "EXCLUDED"
        elif target == "item":
            row, field, value = result.item, "data", p.output | {"explanation": "변경 대기"}
        else:
            row, field, value = result.claims[0], "verification_revision", 2
        setattr(row, field, value)
        for read in (
            lambda: get_quiz_item(session, identifier),
            lambda: get_generation_slots(session, p.job_id),
            lambda: ensure_generation_slots(session, p.job_id),
        ):
            with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
                read()
        assert getattr(row, field) == value and session.is_modified(row)
        session.rollback()


@pytest.mark.parametrize(
    "changes",
    [
        {"correct_choice_id": "Z"},
        {"format": "SUBJECTIVE"},
        {"slot_no": 2},
        {"self_check_passed": False},
        {"claim_ids": ["claim:unknown"]},
        {"estimated_b": 1},
    ],
)
def test_invalid_items_leave_no_partial_record(prepared, changes):
    before = database_state(prepared.engine)
    with pytest.raises(QuizStorageError, match="INVALID_ITEM"):
        save(prepared, prepared.output | changes)
    assert database_state(prepared.engine) == before


def test_existing_item_conflict_preserves_original_and_invalidation(prepared):
    p = prepared
    identifier = save(p)
    with Session(p.engine) as session, session.begin():
        item = session.get(QuizItem, identifier)
        item.invalidated_at, item.invalidation_reason = p.now, "TEST_INVALIDATED"
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="ITEM_CONFLICT"):
        save(p, p.output | {"explanation": "다른 결과"})
    assert save(p) == identifier
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "kind", ["missing_version", "changed_evidence", "backend", "count", "slot"]
)
def test_materialization_rejects_changed_plan_or_unbound_claim(prepared, kind):
    p = prepared
    code = "CLAIM_SNAPSHOT_MISMATCH"
    with Session(p.engine) as session, session.begin():
        job = session.get(QuizGenerationJob, p.job_id)
        data = copy.deepcopy(job.input_snapshot)
        if kind == "missing_version":
            data["slots"][0]["claims"][0]["import_id"] = str(uuid4())
        elif kind == "changed_evidence":
            data["slots"][0]["claims"][0]["claim"]["verification"]["evidence"][0]["excerpt"] = (
                "원본과 다른 근거"
            )
        elif kind == "backend":
            data["execution_backend"] = "OPENAI"
            code = "GENERATION_PLAN_INVALID"
        elif kind == "count":
            session.get(DailySession, p.daily_id).planned_count = 2
            code = "GENERATION_PLAN_INVALID"
        else:
            slot = session.get(QuizSlot, p.slot_id)
            slot.input_snapshot = slot.input_snapshot | {"item_estimated_b": 1.0}
            code = "SLOT_PLAN_MISMATCH"
        job.input_snapshot = data
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match=code), Session(p.engine) as session, session.begin():
        ensure_generation_slots(session, p.job_id)
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "kind",
    [
        "token",
        "expired",
        "epoch",
        "queued",
        "blocked",
        "projection",
        "published",
        "excluded",
        "date",
    ],
)
def test_execution_and_session_boundaries_reject_writes(prepared, monkeypatch, kind):
    p = prepared
    overrides = {}
    code = "EXECUTION_REPLACED"
    with Session(p.engine) as session, session.begin():
        job = session.get(QuizGenerationJob, p.job_id)
        if kind == "token":
            overrides["execution_token"] = uuid4()
        elif kind == "expired":
            job.lease_expires_at = p.now
        elif kind == "epoch":
            overrides["recovery_epoch"] = uuid4()
        elif kind == "queued":
            job.status, job.execution_token, job.lease_expires_at = "QUEUED", None, None
        elif kind in {"blocked", "projection"}:
            control = session.get(LearningControl, 1)
            control.projection_rebuild_required = True
            code = "LEARNING_STATE_PENDING"
            if kind == "blocked":
                control.recovery_epoch, control.recovery_required = uuid4(), True
                code = "RECOVERY_REQUIRED"
        elif kind == "published":
            daily = session.get(DailySession, p.daily_id)
            daily.published_at, daily.status, daily.generation_status = p.now, "READY", "READY"
            code = "SESSION_CLOSED"
        elif kind == "excluded":
            session.get(QuizSlot, p.slot_id).status = "EXCLUDED"
            code = "SLOT_CLOSED"
        else:
            monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(days=1))
            code = "DATE_CHANGED"
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match=code):
        save(p, **overrides)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("phase", ["claims", "slot", "commit"])
def test_failure_rolls_back_item_claims_and_slot_state(prepared, phase):
    p = prepared
    before = database_state(p.engine)

    def fail(connection, cursor, statement, parameters, context, many):
        prefix = "INSERT INTO quiz_item_claims" if phase == "claims" else "UPDATE quiz_slots"
        if statement.startswith(prefix):
            raise RuntimeError("injected artifact failure")

    def fail_commit(connection):
        raise RuntimeError("injected artifact failure")

    name, listener = (
        ("commit", fail_commit) if phase == "commit" else ("before_cursor_execute", fail)
    )
    event.listen(p.engine, name, listener)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            save(p)
    finally:
        event.remove(p.engine, name, listener)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("boundary", ["date", "lease"])
def test_boundary_crossed_after_item_insert_rolls_back_all_artifacts(
    prepared, monkeypatch, boundary
):
    p = prepared
    before = database_state(p.engine)

    def advance(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO quiz_items"):
            later = p.now + timedelta(
                days=1 if boundary == "date" else 0, minutes=5 if boundary == "lease" else 0
            )
            monkeypatch.setattr(storage, "_now", lambda _: later)

    event.listen(p.engine, "after_cursor_execute", advance)
    try:
        code = "DATE_CHANGED" if boundary == "date" else "EXECUTION_REPLACED"
        with pytest.raises(QuizStorageError, match=code):
            save(p)
    finally:
        event.remove(p.engine, "after_cursor_execute", advance)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("operation", ["slots", "item"])
def test_concurrent_storage_converges_on_same_artifact(prepared, operation):
    p = prepared
    if operation == "slots":
        with p.engine.begin() as conn:
            conn.execute(delete(QuizSlot))
    barrier = Barrier(2)

    def run():
        barrier.wait(timeout=5)
        if operation == "item":
            return save(p)
        with Session(p.engine) as session, session.begin():
            return ensure_generation_slots(session, p.job_id)[0].id

    with ThreadPoolExecutor(max_workers=2) as executor:
        values = list(executor.map(lambda _: run(), range(2)))
    assert values[0] == values[1]
    with Session(p.engine) as session:
        model = QuizSlot if operation == "slots" else QuizItem
        assert session.scalar(select(func.count()).select_from(model)) == 1


def test_import_and_restore_preserve_old_artifacts_and_block_new_results(prepared):
    p = prepared
    identifier = save(p)
    before = database_state(p.engine)
    changed = document_for(revision=43)
    changed["claims"][0]["verification"].update(
        revision=2, status="CONTRADICTED", record_id="verification:demo:ready-only:2"
    )
    apply(p.engine, changed)
    imported = database_state(p.engine)
    item = imported["quiz_items"][0]
    assert item["invalidated_at"] is not None and item["invalidation_reason"]
    assert item == before["quiz_items"][0] | {
        "invalidated_at": item["invalidated_at"],
        "invalidation_reason": item["invalidation_reason"],
    }
    with Session(p.engine) as session, session.begin():
        update_scope(session, "knowledge", expected_configuration_version=1, enabled=False)
    prepare_restore(p.engine)
    after = database_state(p.engine)
    assert after["quiz_items"] == imported["quiz_items"]
    for table in ("quiz_slots", "quiz_item_claims"):
        assert after[table] == before[table]
    with Session(p.engine) as session:
        assert (
            get_quiz_item(session, identifier).claims[0].claim_snapshot["verification"]["status"]
            == "VERIFIED"
        )
    with pytest.raises(QuizStorageError, match="RECOVERY_REQUIRED"):
        save(p)


def test_waiting_writer_succeeds_after_first_item_transaction_rolls_back(prepared):
    p = prepared
    with Session(p.engine) as first:
        first.begin()
        abandoned = store_generated_item(
            first, p.job_id, 1, p.output, execution_token=p.token, recovery_epoch=None
        ).item.id
        with ThreadPoolExecutor(max_workers=1) as executor:
            waiting = executor.submit(save, p)
            try:
                deadline = monotonic() + 5
                blocked = False
                while monotonic() < deadline:
                    with p.engine.connect() as connection:
                        blocked = connection.execute(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                                "AND wait_event_type='Lock' AND query LIKE '%learning_control%')"
                            )
                        ).scalar_one()
                    if blocked:
                        break
                    assert not waiting.done()
                    sleep(0.02)
                assert blocked
            finally:
                first.rollback()
            committed = waiting.result(timeout=5)
    assert committed != abandoned
    with Session(p.engine) as session:
        assert get_quiz_item(session, abandoned) is None
        assert len(get_quiz_item(session, committed).claims) == 2


@pytest.mark.parametrize(
    "kind",
    [
        "item_version",
        "item_format",
        "difficulty",
        "invalidation",
        "claim_revision",
        "claim_hash",
        "slot_number",
        "slot_status",
        "duplicate_slot",
        "duplicate_item",
        "orphan_claim",
    ],
)
def test_database_constraints(prepared, kind):
    p = prepared
    identifier = save(p)
    with pytest.raises(IntegrityError), p.engine.begin() as conn:
        if kind.startswith("item_") or kind in {"difficulty", "invalidation"}:
            changes = {
                "item_version": {"version": 2},
                "item_format": {"format": "OTHER"},
                "difficulty": {"estimated_b": float("nan")},
                "invalidation": {"invalidated_at": p.now},
            }[kind]
            conn.execute(update(QuizItem).where(QuizItem.id == identifier).values(**changes))
        elif kind in {"claim_revision", "claim_hash", "orphan_claim"}:
            changes = {
                "claim_revision": {"verification_revision": 0},
                "claim_hash": {"content_hash": "bad"},
                "orphan_claim": {"import_id": uuid4()},
            }[kind]
            conn.execute(
                update(QuizItemClaim).where(QuizItemClaim.item_id == identifier).values(**changes)
            )
        elif kind.startswith("slot_"):
            changes = {"slot_number": {"slot_no": 0}, "slot_status": {"status": "OTHER"}}[kind]
            conn.execute(update(QuizSlot).where(QuizSlot.id == p.slot_id).values(**changes))
        else:
            model, key = (
                (QuizSlot, p.slot_id) if kind == "duplicate_slot" else (QuizItem, identifier)
            )
            row = conn.execute(select(model.__table__).where(model.id == key)).mappings().one()
            conn.execute(insert(model).values(**(dict(row) | {"id": uuid4()})))


@pytest.mark.parametrize("kind", ["format", "algorithm", "claim_id"])
@pytest.mark.parametrize("invalid", [None, 1])
def test_database_rejects_null_or_numeric_json_identity(prepared, kind, invalid):
    p = prepared
    identifier = save(p)
    with pytest.raises(IntegrityError), p.engine.begin() as connection:
        if kind == "format":
            connection.execute(
                update(QuizItem)
                .where(QuizItem.id == identifier)
                .values(data=p.output | {"format": invalid})
            )
        elif kind == "algorithm":
            connection.execute(
                update(QuizItem)
                .where(QuizItem.id == identifier)
                .values(
                    parameters_snapshot=p.plan.parameters.model_dump(mode="json")
                    | {"algorithm_version": invalid}
                )
            )
        else:
            connection.execute(
                update(QuizItemClaim)
                .where(QuizItemClaim.item_id == identifier)
                .values(claim_snapshot={"claim_id": invalid})
            )
