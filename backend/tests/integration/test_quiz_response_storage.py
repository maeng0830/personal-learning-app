import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state
from test_quiz_item_storage import prepared as prepared
from test_quiz_item_storage import save
from test_quiz_response_input import submission

from personal_learning_app import quiz_response_storage as storage
from personal_learning_app.learning_models import (
    Base,
    DailySession,
    LearningControl,
    QuizItem,
    QuizItemClaim,
    QuizResponse,
    QuizSlot,
)
from personal_learning_app.learning_storage import ensure_generation_recipe, ensure_learning_unit
from personal_learning_app.quiz_response_storage import get_response, store_response
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration


@pytest.fixture
def public_item(prepared, monkeypatch):
    p = prepared
    p.item_id = save(p)
    monkeypatch.setattr(storage, "_now", lambda _: p.now)
    with p.engine.begin() as connection:
        connection.execute(
            update(DailySession)
            .where(DailySession.id == p.daily_id)
            .values(status="READY", generation_status="READY", published_at=p.now)
        )
    return p


def accept(p, value):
    with Session(p.engine) as session, session.begin():
        row = store_response(session, p.item_id, value)
        return row.id, row.receipt_seq


@pytest.mark.parametrize("prepared", [False, True], indirect=True)
def test_original_inputs_and_idempotence(public_item):
    p = public_item
    answer = (
        {"format": "SUBJECTIVE", "text": "\n저장할 답변 "}
        if p.output["format"] == "SUBJECTIVE"
        else {"format": "MCQ", "choice_id": "B"}
    )
    value = submission(answer=answer)
    identifier, seq = accept(p, value)
    before = database_state(p.engine)
    assert accept(p, value) == (identifier, seq) and seq == 1
    with Session(p.engine) as session:
        row = get_response(session, item_id=p.item_id)
        assert row.answer == (
            {"format": "SUBJECTIVE", "text": "저장할 답변"}
            if answer["format"] == "SUBJECTIVE"
            else answer
        )
        assert row.confidence == 3 and row.question_version == 1
        assert row.accepted_at == p.now
        assert row.input_snapshot["item"] == p.output
        assert row.input_snapshot["parameters"] == p.plan.parameters.model_dump(mode="json")
        assert row.input_snapshot["slot"] == p.plan.slots[0].model_dump(mode="json")
        assert len(row.input_snapshot["claims"]) == 2
        assert session.get(LearningControl, 1).next_receipt_seq == 2
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "change,code",
    [
        ({"confidence": 2}, "SUBMISSION_CONFLICT"),
        ({"answer": {"format": "MCQ", "choice_id": "B"}}, "SUBMISSION_CONFLICT"),
        ({"submission_key": None}, "ALREADY_ANSWERED"),
    ],
)
def test_conflicts_preserve_original(public_item, change, code):
    p, value = public_item, submission()
    accept(p, value)
    if change.get("submission_key", 1) is None:
        change = {"submission_key": uuid4()}
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match=code):
        accept(p, value | change)
    assert database_state(p.engine) == before


@pytest.mark.parametrize(
    "condition", ["recovery", "date", "unpublished", "invalidated", "unknown_choice", "format"]
)
def test_rejects_new_answer_without_counter_or_partial_data(public_item, monkeypatch, condition):
    p, value = public_item, submission()
    with p.engine.begin() as connection:
        if condition == "recovery":
            connection.execute(
                update(LearningControl).values(
                    recovery_required=True, projection_rebuild_required=True, recovery_epoch=uuid4()
                )
            )
        elif condition == "unpublished":
            connection.execute(
                update(DailySession).values(
                    status="PLANNED", generation_status="RUNNING", published_at=None
                )
            )
        elif condition == "invalidated":
            connection.execute(
                update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
            )
    if condition == "date":
        monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(days=1))
    elif condition == "unknown_choice":
        value["answer"] = {"format": "MCQ", "choice_id": "Z"}
    elif condition == "format":
        value["answer"] = {"format": "SUBJECTIVE", "text": "다른 형식"}
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError):
        accept(p, value)
    assert database_state(p.engine) == before


def test_same_request_survives_date_recovery_and_invalidation(public_item, monkeypatch):
    p, value = public_item, submission()
    original = accept(p, value)
    # 진행 중 생성 작업을 종료해 공개 세션을 보류하지 않습니다.
    with p.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE quiz_generation_jobs SET status='SUCCEEDED', "
                "execution_token=NULL, lease_expires_at=NULL"
            )
        )
        connection.execute(
            update(QuizItem).values(invalidated_at=p.now, invalidation_reason="WITHDRAWN")
        )
    prepare_restore(p.engine)
    monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(days=1))
    before = database_state(p.engine)
    assert accept(p, value) == original
    assert database_state(p.engine) == before


def test_projection_pending_does_not_block_existing_public_item(public_item):
    with public_item.engine.begin() as connection:
        connection.execute(update(LearningControl).values(projection_rebuild_required=True))
    assert accept(public_item, submission())[1] == 1


@pytest.mark.parametrize("phase", ["counter", "commit", "date"])
def test_failure_rolls_back_answer_and_receipt(public_item, monkeypatch, phase):
    p = public_item
    before = database_state(p.engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        if phase == "counter" and statement.startswith("UPDATE learning_control"):
            raise RuntimeError("injected")
        if phase == "date" and statement.startswith("INSERT INTO responses"):
            monkeypatch.setattr(storage, "_now", lambda _: p.now + timedelta(days=1))

    def fail_commit(connection):
        raise RuntimeError("injected")

    event.listen(p.engine, "before_cursor_execute", fail)
    if phase == "commit":
        event.listen(p.engine, "commit", fail_commit)
    try:
        with pytest.raises((RuntimeError, QuizStorageError)):
            accept(p, submission())
    finally:
        event.remove(p.engine, "before_cursor_execute", fail)
        if phase == "commit":
            event.remove(p.engine, "commit", fail_commit)
    assert database_state(p.engine) == before


@pytest.mark.parametrize("same_key", [True, False])
def test_concurrent_submission_converges_or_conflicts(public_item, same_key):
    p, value, barrier = public_item, submission(), Barrier(2)

    def work(index):
        barrier.wait(timeout=10)
        try:
            return accept(
                p, value if same_key or index == 0 else value | {"submission_key": uuid4()}
            )
        except QuizStorageError as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(work, range(2)))
    if same_key:
        assert results[0] == results[1]
    else:
        assert results.count("ALREADY_ANSWERED") == 1
    with Session(p.engine) as session:
        assert session.scalar(select(func.count()).select_from(QuizResponse)) == 1
        assert session.get(LearningControl, 1).next_receipt_seq == 2


def test_different_items_receive_commit_ordered_unique_receipts(public_item):
    p = public_item
    original = p.plan.slots[0]
    selected = original.model_copy(
        update={
            "slot_no": 2,
            "unit": original.unit.model_copy(update={"objective": "UNDERSTAND"}),
            "recipe": original.recipe.model_copy(update={"objective": "UNDERSTAND"}),
        }
    )
    second_id, second_slot = uuid4(), uuid4()
    with Session(p.engine) as session, session.begin():
        unit = ensure_learning_unit(session, selected.unit)
        recipe = ensure_generation_recipe(session, selected.recipe)
        session.add(
            QuizSlot(
                id=second_slot,
                generation_job_id=p.job_id,
                slot_no=2,
                unit_id=unit.id,
                recipe_id=recipe.id,
                input_snapshot=selected.model_dump(mode="json"),
                status="VALIDATED",
            )
        )
        session.flush()
        session.add(
            QuizItem(
                id=second_id,
                slot_id=second_slot,
                version=1,
                format="MCQ",
                estimated_b=selected.item_estimated_b,
                data=p.output | {"slot_no": 2},
                parameters_snapshot=p.plan.parameters.model_dump(mode="json"),
            )
        )
        session.flush()
        session.add_all(
            [
                QuizItemClaim(
                    item_id=second_id,
                    vault_id=c.vault_id,
                    claim_id=c.claim.claim_id,
                    import_id=c.import_id,
                    content_hash=c.claim.claim_content_hash,
                    verification_revision=c.claim.verification.revision,
                    claim_snapshot=c.claim.model_dump(mode="json"),
                )
                for c in selected.claims
            ]
        )
    second = SimpleNamespace(engine=p.engine, item_id=second_id)
    first_value, second_value = submission(), submission()
    # 첫 잠금 보유자가 아직 commit하지 않은 동안 두 번째 제출을 시작합니다.
    # 현재 지식 게이트를 위한 Vault 잠금이 control보다 먼저 직렬화합니다.
    started = Barrier(2)

    def waiting_writer():
        started.wait(timeout=10)
        return accept(second, second_value)

    with ThreadPoolExecutor(1) as pool:
        with Session(p.engine) as session, session.begin():
            first = store_response(session, p.item_id, first_value)
            assert first.receipt_seq == 1
            future = pool.submit(waiting_writer)
            started.wait(timeout=10)
            deadline = monotonic() + 5
            waiting = False
            while monotonic() < deadline:
                with p.engine.connect() as connection:
                    waiting = connection.scalar(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                            "AND wait_event_type='Lock' AND query LIKE '%knowledge_vaults%')"
                        )
                    )
                if waiting:
                    break
                assert not future.done()
                sleep(0.02)
            assert waiting
        assert future.result(timeout=10)[1] == 2
    with Session(p.engine) as session:
        assert session.get(LearningControl, 1).next_receipt_seq == 3


def test_same_key_cannot_be_used_for_another_item(public_item):
    p, value = public_item, submission()
    accept(p, value)
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="SUBMISSION_CONFLICT"):
        with Session(p.engine) as session, session.begin():
            store_response(session, uuid4(), value)
    assert database_state(p.engine) == before


def test_receipt_exhaustion_does_not_store_an_answer(public_item):
    p = public_item
    with p.engine.begin() as connection:
        connection.execute(update(LearningControl).values(next_receipt_seq=2**63 - 1))
    before = database_state(p.engine)
    with pytest.raises(QuizStorageError, match="RECEIPT_EXHAUSTED"):
        accept(p, submission())
    assert database_state(p.engine) == before


def test_read_does_not_flush_and_dirty_response_is_preserved(public_item):
    p = public_item
    with Session(p.engine) as session:
        session.add(QuizResponse())
        assert get_response(session, item_id=p.item_id) is None
        assert len(session.new) == 1
    accept(p, submission())
    with Session(p.engine) as session, session.begin():
        row = get_response(session, item_id=p.item_id)
        row.confidence = 2
        with pytest.raises(QuizStorageError, match="PENDING_QUIZ_CHANGES"):
            get_response(session, item_id=p.item_id)
        assert row.confidence == 2 and session.is_modified(row)
        session.rollback()


@pytest.mark.parametrize(
    "change",
    [
        {"confidence": 0},
        {"confidence": 5},
        {"receipt_seq": 0},
        {"question_version": 2},
        {"answer": {}},
        {"answer": {"format": None}},
        {"answer": {"format": "MCQ", "choice_id": None}},
        {"input_snapshot": {"schema_version": None}},
    ],
)
def test_database_constraints(public_item, change):
    p = public_item
    accept(p, submission())
    before = database_state(p.engine)
    with pytest.raises(IntegrityError), p.engine.begin() as connection:
        connection.execute(update(QuizResponse).values(**change))
    assert database_state(p.engine) == before


def test_migration_preserves_old_control_and_matches_metadata(database_engine, migration_command):
    subprocess.run(migration_command[:-1] + ["0008_quiz_items"], check=True, capture_output=True)
    epoch = uuid4()
    with database_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE learning_control SET recovery_epoch=:epoch, "
                "recovery_required=true, projection_rebuild_required=true"
            ),
            {"epoch": epoch},
        )
    for _ in range(2):
        subprocess.run(migration_command, check=True, capture_output=True)
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        row = connection.execute(select(LearningControl)).mappings().one()
        assert row["recovery_epoch"] == epoch and row["recovery_required"]
        assert row["next_receipt_seq"] == 1
        assert connection.scalar(select(func.count()).select_from(QuizResponse)) == 0
