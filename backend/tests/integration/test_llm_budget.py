import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from learning_llm_helpers import generation_request, slot
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import database_state, seed_restore_data

from personal_learning_app import llm_budget
from personal_learning_app.learning_llm import request_hash
from personal_learning_app.learning_models import (
    Base,
    GenerationAttempt,
    GenerationRequest,
    GradingAttempt,
    GradingJob,
    LearningControl,
    LlmCostEvent,
    LlmReservation,
    QuizResponse,
)
from personal_learning_app.llm_budget import committed_cost, record_cost, reserve_call
from personal_learning_app.openai_request import InputCount, OpenAIPolicy, input_count_body
from personal_learning_app.openai_response import OpenAIAttempt, _usage
from personal_learning_app.quiz_grading_storage import _new_plan
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore

pytestmark = pytest.mark.integration
DECEMBER = date(2026, 12, 1)
JANUARY = date(2027, 1, 1)
MIDNIGHT = datetime(2026, 12, 31, 15, tzinfo=UTC)


@pytest.fixture
def ledger(migrated_engine, monkeypatch):
    seed_restore_data(migrated_engine, include_grading=False)
    monkeypatch.setattr(llm_budget, "_now", lambda _: MIDNIGHT - timedelta(seconds=1))
    with Session(migrated_engine) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        plan = _new_plan(
            session.get(QuizResponse, UUID(int=6005)), "SCRIPTED", "subjective-grading-v1"
        )
        session.add(
            GradingJob(
                id=UUID(int=6007),
                response_id=plan.request.response_id,
                status="RUNNING",
                execution_token=UUID(int=6008),
                lease_expires_at=now + timedelta(minutes=2),
                input_snapshot=plan.model_dump(mode="json"),
            )
        )
    return migrated_engine, plan.request


def generation():
    return generation_request(slot(), slot(2, subjective=True), request_id=uuid4()).model_copy(
        update={"prompt_version": "quiz-generation-v1"}
    )


def policy_and_count(request, tokens=8000, output=4000):
    policy = OpenAIPolicy(
        model="gpt-6.2-sol",
        version=1,
        purpose=request.purpose,
        max_output_tokens=output,
        timeout_seconds=60,
    )
    body = input_count_body(policy, request)
    return policy, InputCount.from_response(
        body, b'{"object":"response.input_tokens","input_tokens":%d}' % tokens
    )


def start(session, request, attempt_id, number=1, *, recovery_epoch=None):
    values = dict(
        id=attempt_id,
        request_id=request.request_id,
        attempt_no=number,
        recovery_epoch=recovery_epoch,
        started_at=func.clock_timestamp(),
    )
    if request.purpose == "QUIZ_GENERATION":
        if number == 1:
            session.execute(
                insert(GenerationRequest).values(
                    id=request.request_id,
                    job_id=UUID(int=5002),
                    input_hash=request_hash(request),
                    input_snapshot=request.model_dump(mode="json"),
                )
            )
        session.execute(insert(GenerationAttempt).values(**values, execution_token=UUID(int=5003)))
    else:
        session.execute(
            insert(GradingAttempt).values(
                **values,
                execution_token=UUID(int=6008),
                job_id=UUID(int=6007),
                input_hash=request_hash(request),
            )
        )


def reserve(engine, request, number=1, **options):
    attempt_id = uuid4()
    with Session(engine) as session, session.begin():
        start(session, request, attempt_id, number)
        call = reserve_call(session, attempt_id, *policy_and_count(request, **options))
        assert call.request_id == request.request_id
    return attempt_id


def receipt(**changes):
    usage = _usage(
        dict(
            input_tokens=6000,
            output_tokens=1500,
            input_tokens_details=dict(cached_tokens=1000, cache_write_tokens=2000),
        )
    )
    return OpenAIAttempt(
        **(
            dict(
                usage=usage,
                model="gpt-6.2-sol",
                service_tier="default",
                request_id="req_a",
                response_id="resp_a",
                http_status=200,
                cost_unconfirmed=False,
            )
            | changes
        )
    )


def test_one_reservation_per_batch_retry_and_month_with_late_usage(ledger, monkeypatch):
    engine, grading = ledger
    request = generation()
    first = reserve(engine, request)
    with Session(engine) as session, session.begin():
        assert reserve_call(session, first, *policy_and_count(request)) is None
        assert committed_cost(session, DECEMBER) == Decimal("0.06")
        assert record_cost(session, first, OpenAIAttempt(), error_code="TIMEOUT").amount is None
        assert committed_cost(session, DECEMBER) == Decimal("0.06")
    with pytest.raises(QuizStorageError, match="RESERVATION_CONFLICT"):
        reserve(engine, request, 2, tokens=8001)
    reserve(engine, grading)
    monkeypatch.setattr(llm_budget, "_now", lambda _: MIDNIGHT)
    reserve(engine, grading, 2)
    with Session(engine) as session, session.begin():
        assert committed_cost(session, DECEMBER) == Decimal("0.12")
        assert committed_cost(session, JANUARY) == Decimal("0.06")
        for _ in range(2):
            assert record_cost(session, first, receipt()).amount == Decimal("0.0261")
        assert committed_cost(session, DECEMBER) == Decimal("0.0861")
        assert committed_cost(session, JANUARY) == Decimal("0.06")
    before = database_state(engine)
    assert len(before["llm_cost_events"]) == 2
    assert len(before["llm_reservations"]) == 3
    with pytest.raises(QuizStorageError, match="SETTLEMENT_CONFLICT"):
        with Session(engine) as session, session.begin():
            record_cost(session, first, receipt(response_id="other"))
    assert database_state(engine) == before


def test_last_shared_balance_is_reserved_once_under_concurrent_attempts(ledger):
    engine, grading = ledger
    # 5 × 1.96 + 0.14 = 9.94. 남은 0.06을 두 목적이 동시에 예약합니다.
    for _ in range(5):
        reserve(engine, generation(), tokens=272000, output=128000)
    reserve(engine, generation(), output=12000)
    barrier = Barrier(2)

    def compete(request):
        barrier.wait(timeout=5)
        try:
            return reserve(engine, request)
        except QuizStorageError as error:
            assert error.code == "BUDGET_UNAVAILABLE"
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(compete, (grading, generation())))
    assert results.count(None) == 1
    with Session(engine) as session:
        assert committed_cost(session, DECEMBER) == Decimal(10)
    state = database_state(engine)
    assert len(state["generation_attempts"]) + len(state["grading_attempts"]) == 7
    assert len(state["llm_reservations"]) == 7


def test_parallel_first_month_and_double_settlement(ledger):
    engine, grading = ledger
    barrier = Barrier(2)

    def run(request):
        barrier.wait(timeout=5)
        return reserve(engine, request)

    def settle(attempt_id):
        barrier.wait(timeout=5)
        with Session(engine) as session, session.begin():
            return record_cost(session, attempt_id, receipt()).amount

    with ThreadPoolExecutor(2) as pool:
        first, _ = pool.map(run, (grading, generation()))
        assert list(pool.map(settle, [first, first])) == [Decimal("0.0261")] * 2
    with Session(engine) as session:
        assert committed_cost(session, DECEMBER) == Decimal("0.0861")
    assert len(database_state(engine)["llm_cost_events"]) == 1


def test_provider_identifiers_cannot_settle_a_second_attempt(ledger):
    engine, grading = ledger
    first = reserve(engine, generation())
    second = reserve(engine, grading)
    with Session(engine) as session, session.begin():
        for attempt_id in (first, second):
            record_cost(session, attempt_id, OpenAIAttempt(), error_code="TIMEOUT")
        record_cost(session, first, receipt())
    for duplicate in (receipt(request_id="req_b"), receipt(response_id="resp_b")):
        with pytest.raises(QuizStorageError, match="SETTLEMENT_CONFLICT"):
            with Session(engine) as session, session.begin():
                record_cost(session, second, duplicate)
    with Session(engine) as session, session.begin():
        assert committed_cost(session, DECEMBER) == Decimal("0.0861")
        record_cost(session, second, receipt(request_id="req_b", response_id="resp_b"))
        assert committed_cost(session, DECEMBER) == Decimal("0.0522")


def test_count_mismatch_and_post_reservation_failure_roll_back_attempt(ledger):
    engine, grading = ledger
    before = database_state(engine)
    policy, count = policy_and_count(grading)
    for mismatch in (True, False):
        with pytest.raises(QuizStorageError, match="INPUT_COUNT_MISMATCH" if mismatch else "abort"):
            with Session(engine) as session, session.begin():
                attempt_id = uuid4()
                start(session, grading, attempt_id)
                if mismatch:
                    reserve_call(session, attempt_id, policy, policy_and_count(generation())[1])
                else:
                    reserve_call(session, attempt_id, policy, count)
                    raise QuizStorageError("abort")
        assert database_state(engine) == before
    with Session(engine) as session, session.begin():
        start(session, grading, attempt_id)
    with pytest.raises(QuizStorageError, match="NEW_ATTEMPT_REQUIRED"):
        with Session(engine) as session, session.begin():
            reserve_call(session, attempt_id, policy, count)
    with pytest.raises(QuizStorageError, match="RESERVATION_CONFLICT"):
        reserve(engine, grading, 2)


def test_incomplete_usage_cannot_be_replaced_with_different_totals(ledger):
    engine, grading = ledger
    attempt_id = reserve(engine, grading)
    partial = _usage({"input_tokens": 6000, "output_tokens": 1500})
    with Session(engine) as session, session.begin():
        value = receipt(usage=partial, cost_unconfirmed=True)
        assert record_cost(session, attempt_id, value).status == "UNCONFIRMED"
        assert committed_cost(session, DECEMBER) == Decimal("0.06")
    other = _usage(
        dict(
            input_tokens=5000,
            output_tokens=1500,
            input_tokens_details=dict(cached_tokens=1000, cache_write_tokens=2000),
        )
    )
    with pytest.raises(QuizStorageError, match="SETTLEMENT_CONFLICT"):
        with Session(engine) as session, session.begin():
            record_cost(session, attempt_id, receipt(usage=other))
    with Session(engine) as session, session.begin():
        assert record_cost(session, attempt_id, receipt()).amount == Decimal("0.0261")
        assert committed_cost(session, DECEMBER) == Decimal("0.0261")


def test_reject_unsafe_metadata_and_invalid_transaction_before_charging(ledger):
    engine, grading = ledger
    attempt_id = reserve(engine, grading)
    with Session(engine) as session, pytest.raises(RuntimeError, match="explicit"):
        record_cost(session, attempt_id, receipt())
    with pytest.raises(QuizStorageError, match="INVALID_COST_METADATA"):
        with Session(engine) as session, session.begin():
            record_cost(session, attempt_id, receipt(request_id="private text"))
    assert database_state(engine)["llm_cost_events"] == []


@pytest.mark.parametrize("settled", [False, True])
def test_late_anomaly_preserves_history_and_blocks_next_month(ledger, monkeypatch, settled):
    engine, grading = ledger
    attempt_id = reserve(engine, grading)
    original = receipt() if settled else receipt(usage=None, cost_unconfirmed=True)
    with Session(engine) as session, session.begin():
        record_cost(session, attempt_id, original)
    monkeypatch.setattr(llm_budget, "_now", lambda _: MIDNIGHT)
    with Session(engine) as session, session.begin():
        anomaly = receipt(model="other", request_id=None, cost_unconfirmed=True)
        for _ in range(2):
            assert record_cost(session, attempt_id, anomaly).status == "REVIEW"
        assert committed_cost(session, DECEMBER) == Decimal("0.0261" if settled else "0.06")
    assert len(database_state(engine)["llm_cost_events"]) == 2
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        reserve(engine, generation())


def test_review_blocks_even_next_month_and_history_is_immutable(ledger, monkeypatch):
    engine, grading = ledger
    attempt_id = reserve(engine, grading)
    with Session(engine) as session, session.begin():
        assert record_cost(session, attempt_id, receipt(model="other")).status == "REVIEW"
        assert committed_cost(session, DECEMBER) == Decimal("0.06")
    monkeypatch.setattr(llm_budget, "_now", lambda _: MIDNIGHT)
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        reserve(engine, generation())
    for statement in (
        delete(LlmReservation),
        delete(LlmCostEvent),
        update(LlmReservation).values(reserved_usd=1),
        update(LlmCostEvent).values(receipt={}),
    ):
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(statement)


def test_restore_blocks_new_reservations_but_allows_late_cost_only(ledger):
    engine, grading = ledger
    attempt_id = reserve(engine, grading)
    prepare_restore(engine)
    before = database_state(engine)
    with Session(engine) as session, session.begin():
        assert record_cost(session, attempt_id, receipt()).amount == Decimal("0.0261")
    after = database_state(engine)
    assert after == before | {"llm_cost_events": after["llm_cost_events"]}
    with engine.begin() as conn:
        conn.execute(update(LearningControl).values(recovery_required=False))
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        reserve(engine, generation())


@pytest.mark.fresh_database
def test_migration_preserves_old_attempts_without_reserving(database_engine, migration_command):
    subprocess.run(migration_command[:-1] + ["0018_llm_policies"], check=True, capture_output=True)
    seed_restore_data(
        database_engine, include_grading_attempts=True, include_generation_requests=True
    )
    before = database_state(database_engine, reflect=True)
    subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(database_engine) == before | {
        "correction_results": [],
        "correction_study_approvals": [],
        "review_issues": [],
        "review_proposals": [],
        "review_decisions": [],
        "llm_input_counts": [],
        "llm_budget_months": [],
        "llm_reservations": [],
        "llm_cost_events": [],
        "llm_restore_windows": [],
        "llm_reconciliations": [],
        "llm_attempt_checks": [],
        "llm_month_checks": [],
    }
    with database_engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
