import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from llm_budget_helpers import policy_and_count, receipt
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_knowledge_recovery import COMMAND, database_state, run_terminal
from test_llm_budget import (
    DECEMBER,
    JANUARY,
    MIDNIGHT,
    generation,
    reserve,
    start,
)
from test_llm_budget import ledger as ledger

from personal_learning_app import llm_budget, llm_reconciliation, recovery
from personal_learning_app.learning_models import (
    GradingJob,
    LearningControl,
    LlmAttemptCheck,
    LlmMonthCheck,
    LlmReconciliation,
    QuizGenerationJob,
)
from personal_learning_app.llm_budget import committed_cost, record_cost, reserve_call
from personal_learning_app.llm_reconciliation import (
    CostEvidence,
    confirm_costs,
    plan_costs,
    preview_costs,
    required_months,
)
from personal_learning_app.openai_response import OpenAIAttempt
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery

pytestmark = pytest.mark.integration
FEBRUARY = date(2027, 2, 1)


def proof(attempts, months=None, *, backup=None, digest="a"):
    return CostEvidence("PROJECT", "operator-1", digest * 64, backup, attempts, months or {})


def resume(engine, settings):
    resume_recovery(engine, plan_recovery(engine, settings), settings)


def test_restore_requires_all_attempts_and_months_then_releases_only_cost_hold(
    ledger, database_settings, monkeypatch
):
    engine, grading = ledger
    first = reserve(engine, generation())
    second = reserve(engine, grading)
    with Session(engine) as session, session.begin():
        record_cost(session, first, OpenAIAttempt(), error_code="TIMEOUT")
        record_cost(session, second, receipt(model="other"))
    monkeypatch.setattr(llm_reconciliation, "_now", lambda _: MIDNIGHT + timedelta(days=31))
    prepare_restore(engine, backup_month=JANUARY)
    evidence = proof(
        {first: Decimal("0"), second: Decimal("0.07")},
        {DECEMBER: Decimal("0.47"), JANUARY: Decimal("0"), FEBRUARY: Decimal("9.94")},
        backup=JANUARY,
    )
    with pytest.raises(QuizStorageError, match="BUSY"):
        confirm_costs(engine, plan_costs(engine), evidence)
    resume(engine, database_settings)
    before = database_state(engine)
    plan = plan_costs(engine)
    assert not plan.recovery_required and plan.restore_pending
    assert required_months(plan, JANUARY) == [DECEMBER, JANUARY, FEBRUARY]
    assert {row.attempt_id: row.review_no for row in plan.attempts} == {first: 0, second: 1}
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        reserve(engine, generation())
    for invalid in (
        replace(evidence, attempts={first: Decimal(0)}),
        replace(evidence, attempts={first: Decimal("-1"), second: Decimal(0)}),
        replace(evidence, attempts={first: Decimal("NaN"), second: Decimal(0)}),
        replace(evidence, months=evidence.months | {JANUARY: Decimal("0.0000000001")}),
        replace(evidence, months={DECEMBER: Decimal("0.47"), FEBRUARY: Decimal(0)}),
        replace(evidence, months=evidence.months | {DECEMBER: Decimal("0.06")}),
        replace(evidence, backup_month=date(2027, 3, 1)),
        replace(evidence, evidence_hash="secret"),
        replace(evidence, operator=""),
        replace(evidence, source="SHARED"),
    ):
        with pytest.raises(QuizStorageError):
            confirm_costs(engine, plan, invalid)
    assert preview_costs(plan, evidence) == {
        DECEMBER: Decimal("0.40"),
        JANUARY: Decimal(0),
        FEBRUARY: Decimal("9.94"),
    }
    assert database_state(engine) == before
    confirmation = confirm_costs(engine, plan, evidence)
    after = database_state(engine)
    assert {name for name in after if before[name] != after[name]} == {
        "llm_attempt_checks",
        "llm_month_checks",
        "llm_reconciliations",
        "llm_budget_months",
    }
    audit = after["llm_reconciliations"][0]
    assert audit["id"] == confirmation and audit["recovery_epoch"] == plan.epoch
    assert audit["source"] == "PROJECT" and audit["operator"] == "operator-1"
    assert audit["evidence_hash"] == evidence.evidence_hash and audit["confirmed_at"]
    assert len(after["llm_month_checks"]) == 3
    assert not plan_costs(engine).restore_pending and not plan_costs(engine).attempts
    with Session(engine) as session:
        for month, total in evidence.months.items():
            assert committed_cost(session, month) == total
        report = llm_budget.usage_view(session, session.get(LearningControl, 1), DECEMBER, 1)
        assert Decimal(report["budget"]["settled_usd"]) == Decimal("0.47")
        assert Decimal(report["adjustment_usd"]) == Decimal("0.40")
        assert not any(a["review_required"] for a in report["attempts"])
        assert {a["source"] for a in report["attempts"]} == {"CHECKED"}
        assert {Decimal(a["amount_usd"]) for a in report["attempts"]} == {
            Decimal(0),
            Decimal("0.07"),
        }
    with pytest.raises(QuizStorageError, match="COST_PLAN_CHANGED"):
        confirm_costs(engine, plan, evidence)
    assert database_state(engine) == after
    # 새 epoch에서 적법하게 점유한 작업만 남은 USD 0.06을 사용할 수 있습니다.
    monkeypatch.setattr(llm_budget, "_now", llm_reconciliation._now)
    with Session(engine) as session, session.begin():
        session.execute(
            update(QuizGenerationJob).values(
                status="RUNNING",
                recovery_previous_status=None,
                execution_token=UUID(int=5003),
                lease_expires_at=func.clock_timestamp() + timedelta(minutes=1),
                recovery_epoch=plan.epoch,
            )
        )
        key = uuid4()
        request = generation()
        start(session, request, key, recovery_epoch=plan.epoch)
        assert reserve_call(session, key, *policy_and_count(request))
        assert committed_cost(session, FEBRUARY) == Decimal(10)
    with pytest.raises(QuizStorageError, match="BUDGET_UNAVAILABLE"):
        reserve(engine, generation())


def test_repeat_restore_rejects_old_epoch_and_evidence_without_duplicating_adjustment(
    migrated_engine, database_settings
):
    engine = migrated_engine
    month = plan_costs(engine).today.replace(day=1)
    prepare_restore(engine, backup_month=month)
    resume(engine, database_settings)
    plan = plan_costs(engine)
    evidence = proof({}, {month: Decimal("10.12")}, backup=month)
    confirm_costs(engine, plan, evidence)
    prepare_restore(engine, backup_month=month)
    resume(engine, database_settings)
    current = plan_costs(engine)
    assert current.epoch != plan.epoch and current.restore_pending
    with pytest.raises(QuizStorageError, match="COST_PLAN_CHANGED"):
        confirm_costs(engine, plan, evidence)
    with pytest.raises(QuizStorageError, match="DUPLICATE_EVIDENCE"):
        confirm_costs(engine, current, evidence)
    new = replace(evidence, evidence_hash="b" * 64)
    assert preview_costs(current, new) == {month: Decimal(0)}
    confirm_costs(engine, current, new)
    with Session(engine) as session:
        assert committed_cost(session, month) == Decimal("10.12")
    for model in (LlmReconciliation, LlmMonthCheck):
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(delete(model))


def test_in_flight_then_manual_cost_and_late_discrepancy_require_separate_review(ledger):
    engine, grading = ledger
    key = reserve(engine, grading)
    evidence = proof({key: Decimal("0.02")})
    with pytest.raises(QuizStorageError, match="BUSY"):
        confirm_costs(engine, plan_costs(engine), evidence)
    with engine.begin() as conn:
        conn.execute(update(GradingJob).values(lease_expires_at=func.clock_timestamp()))
    plan = plan_costs(engine)
    with Session(engine) as session, session.begin():
        record_cost(session, key, OpenAIAttempt(), error_code="TIMEOUT")
    with pytest.raises(QuizStorageError, match="COST_PLAN_CHANGED"):
        confirm_costs(engine, plan, evidence)
    confirm_costs(engine, plan_costs(engine), evidence)
    with Session(engine) as session, session.begin():
        assert record_cost(session, key, receipt()).status == "REVIEW"
        assert committed_cost(session, DECEMBER) == Decimal("0.02")
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        reserve(engine, generation())
    confirm_costs(engine, plan_costs(engine), proof({key: Decimal("0.0261")}, digest="b"))
    with Session(engine) as session:
        assert committed_cost(session, DECEMBER) == Decimal("0.0261")
        assert session.scalar(select(func.count()).select_from(LlmAttemptCheck)) == 2
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(update(LlmAttemptCheck).values(amount_usd=0))
    reserve(engine, generation())


def test_concurrent_approval_and_failure_after_inserting_attempt_roll_back(
    ledger, database_settings, monkeypatch
):
    engine, grading = ledger
    key = reserve(engine, grading)
    monkeypatch.setattr(llm_reconciliation, "_now", lambda _: MIDNIGHT)
    prepare_restore(engine, backup_month=JANUARY)
    resume(engine, database_settings)
    before = database_state(engine)
    plan = plan_costs(engine)
    evidence = proof(
        {key: Decimal("0.05")}, {DECEMBER: Decimal("1"), JANUARY: Decimal(0)}, backup=JANUARY
    )

    monkeypatch.setattr(llm_reconciliation, "_now", lambda _: MIDNIGHT + timedelta(days=1))
    with pytest.raises(QuizStorageError, match="COST_PLAN_CHANGED"):
        confirm_costs(engine, plan, evidence)
    monkeypatch.setattr(llm_reconciliation, "_now", lambda _: MIDNIGHT)

    def abort(conn, cursor, statement, *args):
        if statement.startswith("INSERT INTO llm_month_checks"):
            raise RuntimeError("injected")

    event.listen(engine, "before_cursor_execute", abort)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            confirm_costs(engine, plan, evidence)
    finally:
        event.remove(engine, "before_cursor_execute", abort)
    assert database_state(engine) == before
    barrier = Barrier(2)

    def compete(digest):
        barrier.wait(timeout=5)
        try:
            confirm_costs(engine, plan, replace(evidence, evidence_hash=digest * 64))
            return True
        except QuizStorageError as error:
            assert error.code == "COST_PLAN_CHANGED"
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(compete, ["a", "b"])) == 1
    assert len(database_state(engine)["llm_reconciliations"]) == 1


def test_cli_read_only_cancel_then_explicit_confirmation(
    migrated_engine, database_settings, monkeypatch
):
    engine = migrated_engine
    month = plan_costs(engine).today.replace(day=1)
    prepare_restore(engine, backup_month=month)
    resume(engine, database_settings)
    before = database_state(engine)
    monkeypatch.setattr(recovery, "load_settings", lambda: database_settings)
    monkeypatch.setattr(recovery.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(recovery.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(recovery.sys.stderr, "isatty", lambda: True)
    assert recovery.main(["reconcile-costs", "--dry-run"]) == 0
    assert recovery.main(["reconcile-costs"]) == 1
    for answer in ("cancel", "RECONCILE"):
        status, output = run_terminal(
            ["reconcile-costs"],
            [
                ("전용 키는 KEY > ", "KEY"),
                ("담당자 ID > ", "operator"),
                ("SHA-256(소문자) > ", "c" * 64),
                ("누락액 포함) > ", "0.4"),
                ("RECONCILE 입력 > ", answer),
            ],
            command=COMMAND,
        )
        assert "별도 조정 0.4" in output
        if answer == "cancel":
            assert status == 1 and database_state(engine) == before
        else:
            assert status == 0 and "비용 확인 완료" in output
    assert not plan_costs(engine).restore_pending


def test_unconfirmed_restore_range_survives_new_epoch_until_approval(
    migrated_engine, database_settings, monkeypatch
):
    engine = migrated_engine
    monkeypatch.setattr(llm_reconciliation, "_now", lambda _: MIDNIGHT + timedelta(days=31))
    before = database_state(engine)
    with pytest.raises(QuizStorageError, match="INVALID_BACKUP_MONTH"):
        prepare_restore(engine, backup_month=date(2027, 3, 1))
    assert database_state(engine) == before
    prepare_restore(engine, backup_month=DECEMBER)
    resume(engine, database_settings)
    first = plan_costs(engine)
    prepare_restore(engine, backup_month=FEBRUARY)
    prepare_restore(engine, backup_month=FEBRUARY)
    resume(engine, database_settings)
    plan = plan_costs(engine)
    assert plan.epoch != first.epoch and plan.backup_month == DECEMBER
    with pytest.raises(QuizStorageError, match="INVALID_BACKUP_MONTH"):
        confirm_costs(engine, plan, proof({}, {FEBRUARY: Decimal(0)}, backup=FEBRUARY))
    totals = {DECEMBER: Decimal("1.3"), JANUARY: Decimal(0), FEBRUARY: Decimal(0)}
    confirm_costs(engine, plan, proof({}, totals, backup=DECEMBER))
    prepare_restore(engine, backup_month=FEBRUARY)
    resume(engine, database_settings)
    assert plan_costs(engine).backup_month == FEBRUARY


def test_new_anomalies_reopen_review_but_replayed_receipts_do_not(ledger):
    engine, grading = ledger
    key = reserve(engine, grading)
    with engine.begin() as conn:
        conn.execute(update(GradingJob).values(lease_expires_at=func.clock_timestamp()))
    original = receipt(model="other")
    with Session(engine) as session, session.begin():
        record_cost(session, key, original)
    confirm_costs(engine, plan_costs(engine), proof({key: Decimal("0.01")}))
    with Session(engine) as session, session.begin():
        record_cost(session, key, original)
    assert not plan_costs(engine).attempts
    with Session(engine) as session, session.begin():
        assert record_cost(session, key, receipt()).status == "REVIEW"
    stale = plan_costs(engine)
    with Session(engine) as session, session.begin():
        record_cost(session, key, receipt(service_tier="priority"))
        assert committed_cost(session, DECEMBER) == Decimal("0.01")
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        reserve(engine, generation())
    evidence = proof({key: Decimal("0.0261")}, digest="b")
    with pytest.raises(QuizStorageError, match="COST_PLAN_CHANGED"):
        confirm_costs(engine, stale, evidence)
    confirm_costs(engine, plan_costs(engine), evidence)
    with Session(engine) as session, session.begin():
        for item in (original, receipt(), receipt(service_tier="priority")):
            record_cost(session, key, item)
        assert committed_cost(session, DECEMBER) == Decimal("0.0261")
    assert not plan_costs(engine).attempts
    assert len(database_state(engine)["llm_cost_events"]) == 3
    reserve(engine, generation())


def test_monthly_totals_do_not_issue_one_query_per_month(migrated_engine, database_settings):
    engine = migrated_engine
    today = plan_costs(engine).today
    start_month = date(today.year - 2, today.month, 1)
    prepare_restore(engine, backup_month=start_month)
    resume(engine, database_settings)
    plan = plan_costs(engine)
    totals = {m: Decimal("0.30") for m in required_months(plan, start_month)}
    confirm_costs(engine, plan, proof({}, totals, backup=start_month))
    queries = []

    def capture(conn, cursor, statement, *args):
        if "llm_month_checks" in statement:
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert dict(plan_costs(engine).totals) == totals
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(queries) == 1


@pytest.mark.fresh_database
def test_migration_preserves_legacy_review_and_rejects_lossy_downgrade(ledger, migration_command):
    engine, grading = ledger
    key = reserve(engine, grading)
    with Session(engine) as session, session.begin():
        record_cost(session, key, receipt(model="other"))
    before = database_state(engine)
    downgrade = migration_command[:-2] + ["downgrade", "0019_llm_budget"]
    subprocess.run(downgrade, check=True, capture_output=True)
    legacy = database_state(engine, reflect=True)
    assert "occurrence" not in legacy["llm_cost_events"][0]
    subprocess.run(migration_command, check=True, capture_output=True)
    assert database_state(engine) == before
    assert plan_costs(engine).attempts[0].review_no == 1
    with Session(engine) as session, session.begin():
        record_cost(session, key, receipt(service_tier="priority"))
    again = database_state(engine)
    assert subprocess.run(downgrade, capture_output=True).returncode != 0
    assert database_state(engine) == again
