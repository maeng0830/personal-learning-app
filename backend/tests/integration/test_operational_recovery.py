"""실제 덤프 검사와 집중 검증이 같은 가상 정정·비용 이력을 사용합니다."""

import json
import subprocess
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import pytest
from knowledge_helpers import SCOPE, document, encoded_export
from llm_budget_helpers import policy_and_count
from sqlalchemy.orm import Session
from test_admin_cli import run_terminal
from test_corrections import corrected, report
from test_knowledge_recovery import CLAIM, COMMAND, database_state, seed_restore_data
from test_knowledge_storage import apply, register
from test_llm_budget import generation
from test_review import blocked, proposal

from personal_learning_app.correction_study import StudyDecision, review_study
from personal_learning_app.corrections import export_requests, receive_result
from personal_learning_app.knowledge_models import KnowledgeScope
from personal_learning_app.learning_models import LearningControl
from personal_learning_app.llm_budget import reconciliation_required, reserve_call
from personal_learning_app.llm_reconciliation import plan_costs, required_months
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery import prepare_restore
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery
from personal_learning_app.review import Decision, ReviewExport, decide, import_review

pytestmark = pytest.mark.integration
PENDING = UUID(int=9004)


def seed_correction(engine):
    # 학습 문항의 근거를 바꾸지 않도록 별도 Vault에서 정정 후 학습 승인까지 진행합니다.
    mapping = SCOPE.model_copy(
        update={"scope_key": "review", "vault_id": "vault:review", "relative_dir": "review"}
    )
    register(engine, mapping)
    before = blocked() | dict(manifest_id="review-r42", vault_id=mapping.vault_id)
    apply(engine, before)
    value = proposal() | dict(manifest_id="review-proposal", vault_id=mapping.vault_id)
    raw, _ = encoded_export(value)
    with Session(engine) as session, session.begin():
        version = session.get(KnowledgeScope, mapping.scope_key).configuration_version
        row, created = import_review(
            session,
            mapping,
            version,
            ReviewExport.model_validate_json(raw),
            sha256(raw).hexdigest(),
        )
        assert created
        issue_id = row.issue_id
        decide(
            session,
            issue_id,
            Decision(
                action="APPROVE",
                expected_version=1,
                revision=row.revision,
                patch_hash=row.patch_hash,
                expected_note_hash=value["patch"]["expected_note_hash"],
            ),
        )
    (request,) = export_requests(engine, mapping.scope_key)["requests"]
    after = corrected() | dict(manifest_id="review-r43", vault_id=mapping.vault_id)
    apply(engine, after)
    result = report(request, full=after) | dict(
        manifest_id="review-result", vault_id=mapping.vault_id
    )
    with TemporaryDirectory() as root:
        folder = Path(root) / mapping.relative_dir / "results"
        folder.mkdir(parents=True)
        raw, meta = encoded_export(result)
        (folder / "review-result.json").write_bytes(raw)
        (folder / "review-result.meta.json").write_bytes(meta)
        assert receive_result(engine, Path(root), "review-result")["status"] == "COMPLETED"
    with Session(engine) as session, session.begin():
        detail = review_study(session, issue_id, CLAIM)
        review_study(
            session,
            issue_id,
            CLAIM,
            StudyDecision(
                expected_version=detail["issue_version"],
                import_id=detail["import_id"],
                content_hash=detail["current"]["content_hash"],
                confirmed=True,
            ),
        )


def history_digest(engine):
    # 준비·재개·비용 확인 중에도 바뀌지 않아야 하는 행만 정렬된 상태로 비교합니다.
    state = database_state(engine)
    history = {
        name: state[name]
        for name in (
            "responses",
            "generation_attempts",
            "grading_attempts",
            "llm_input_counts",
            "llm_reservations",
            "llm_cost_events",
            "review_issues",
            "review_proposals",
            "review_decisions",
            "correction_results",
            "correction_study_approvals",
            "knowledge_blocks",
        )
    }
    assert all(history.values())
    assert history["review_decisions"][0]["request_status"] == "COMPLETED"
    assert (
        history["knowledge_blocks"][0]["study_import_id"]
        == history["correction_study_approvals"][0]["import_id"]
    )
    assert {r["attempt_id"] for r in history["llm_reservations"]} == {UUID(int=9002), PENDING}
    assert history["llm_cost_events"][0]["amount_usd"] == Decimal("0.0261")
    return sha256(json.dumps(history, sort_keys=True, default=str).encode()).hexdigest()


def verify_cost_recovery(engine):
    plan = plan_costs(engine)
    assert not plan.recovery_required and plan.restore_pending
    (item,) = plan.attempts
    assert item.attempt_id == PENDING and not item.active and item.amount == Decimal("0.06")
    before = database_state(engine)
    with pytest.raises(QuizStorageError, match="COST_RECONCILIATION_REQUIRED"):
        with Session(engine) as session, session.begin():
            reserve_call(session, uuid4(), *policy_and_count(generation()))
    result = subprocess.run(
        COMMAND + ["reconcile-costs", "--dry-run"], capture_output=True, text=True
    )
    assert result.returncode == 0 and str(PENDING) in result.stdout
    assert database_state(engine) == before

    # 미확정 예약을 0.02로 대조하고, 백업에 없는 0.10은 월 조정액으로만 반영합니다.
    totals = dict(plan.totals)
    totals[item.month] += Decimal("0.02") - item.amount + Decimal("0.10")
    answers = [
        ("전용 키는 KEY > ", "PROJECT"),
        ("담당자 ID > ", "test-operator"),
        ("SHA-256(소문자) > ", "a" * 64),
        (f"{PENDING} 실제 USD(무료 확인 시 0) > ", "0.02"),
    ]
    for month in required_months(plan, plan.backup_month):
        amount = totals.setdefault(month, Decimal(0))
        answers.append((f"{month:%Y-%m} 증빙 월 합계 USD(누락액 포함) > ", format(amount, "f")))
    answers.append(("RECONCILE 입력 > ", "RECONCILE"))
    status, transcript = run_terminal(["reconcile-costs"], answers, command=COMMAND)
    assert status == 0 and "비용 확인 완료" in transcript
    after = database_state(engine)
    assert {table for table in before if before[table] != after[table]} <= {
        "llm_attempt_checks",
        "llm_month_checks",
        "llm_reconciliations",
        "llm_budget_months",
    }
    (check,) = after["llm_attempt_checks"]
    assert check["attempt_id"] == PENDING and check["amount_usd"] == Decimal("0.02")
    assert sum(r["verified_usd"] - r["known_usd"] for r in after["llm_month_checks"]) == Decimal(
        "0.10"
    )
    verified = plan_costs(engine)
    assert (
        not verified.restore_pending and not verified.attempts and dict(verified.totals) == totals
    )
    with Session(engine) as session:
        assert not reconciliation_required(session, session.get(LearningControl, 1))
    status, _ = run_terminal(["reconcile-costs"], [], command=COMMAND)
    assert status == 0 and database_state(engine) == after


def test_resume_preserves_approvals_and_requires_separate_cost_check(
    migrated_engine, database_settings
):
    engine = migrated_engine
    seed_restore_data(
        engine,
        include_outcomes=True,
        include_events=True,
        include_projection=True,
        include_grading_attempts=True,
        include_costs=True,
    )
    seed_correction(engine)
    original = history_digest(engine)
    prepare_restore(engine, backup_month=plan_costs(engine).today.replace(day=1))
    value = document(44)
    value["concepts"][0]["learning_objectives"].append("UNDERSTAND")
    value["claims"][0]["verification"].update(
        status="CONTRADICTED", revision=2, record_id="verification:demo:ready-only:2"
    )
    apply(engine, value)
    resume_recovery(engine, plan_recovery(engine, database_settings), database_settings)
    verify_cost_recovery(engine)
    assert history_digest(engine) == original
