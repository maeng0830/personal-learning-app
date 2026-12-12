"""웹 앱을 시작하기 전 복원 대상 DB의 가져오기 권한과 출제 상태를 차단합니다."""

import os
import re
import sys
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from personal_learning_app.auth import AdminCredential
from personal_learning_app.db import Database
from personal_learning_app.knowledge_models import KnowledgeImportToken, KnowledgeScope
from personal_learning_app.learning_replay_storage import prepare_replay_restore
from personal_learning_app.llm_reconciliation import (
    CostEvidence,
    confirm_costs,
    plan_costs,
    preview_costs,
    required_months,
    save_restore_window,
)
from personal_learning_app.quiz_grading_storage import prepare_grading_restore
from personal_learning_app.quiz_storage import (
    QuizStorageError,
    _lock_control,
    prepare_generation_restore,
)
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery
from personal_learning_app.settings import load_settings

USAGE = (
    "사용법: python -m personal_learning_app.recovery "
    "{prepare-restore|resume-jobs [--dry-run]|reconcile-costs [--dry-run]}"
)


def _resume(engine, settings, *, dry_run):
    plan = plan_recovery(engine, settings)
    if plan.epoch is None:
        print("재개할 복원 작업이 없습니다.")
        return 0
    print(f"복구 epoch: {plan.epoch}, 전역 보류: {plan.recovery_required}")
    for decision in plan.decisions:
        print(
            f"{decision.kind} {decision.job_id or '-'}: {decision.status or '-'} "
            f"(이전 {decision.previous_status or '-'}) → {decision.action} / {decision.reason}"
        )
    if dry_run:
        print("읽기 전용 계획입니다. 상태·시도·projection은 변경하지 않았습니다.")
        return 0
    print("관리자 비밀번호 재설정을 완료한 복원 대상인지 확인해 주세요.")
    if input("이 계획을 재검사하고 적용하려면 RESUME를 입력하세요: ") != "RESUME":
        print("작업 재개를 취소했습니다.")
        return 1
    resume_recovery(engine, plan, settings)
    print("비용 확인은 별도입니다. reconcile-costs --dry-run으로 조회해 주세요.")
    print(
        "복구 계획 적용 완료: 개별 보류 사유를 확인해 주세요. 생성은 오늘 화면 POST가 필요합니다."
    )
    return 0


def _amount(prompt):
    value = input(prompt)
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,9})?", value):
        raise QuizStorageError("INVALID_COST_EVIDENCE")
    return Decimal(value)


def _reconcile(engine, *, dry_run):
    plan = plan_costs(engine)
    print(
        f"서울 기준 {plan.today} / 복구 ID {plan.epoch or '-'} / "
        f"복원 비용 확인 필요 {plan.restore_pending}"
    )
    if plan.restore_pending:
        if not plan.backup_month:
            print(
                "대조 시작 월이 없습니다. prepare-restore에서 최초 미확인 백업 월을 지정해 주세요."
            )
            return 0 if dry_run else 1
        print(f"대조 시작 월 {plan.backup_month:%Y-%m} (이전 미확인 기간 포함)")
    for month, total in plan.totals:
        print(f"{month:%Y-%m} 원장 합계 USD {total:f} (미확정 예약 포함)")
    for item in plan.attempts:
        state = (
            "실행 중"
            if item.active
            else f"과금 이상 {item.review_no}회"
            if item.review_no
            else "미확정"
        )
        print(f"{item.attempt_id} {item.reserved_at.isoformat()} {state} USD {item.amount:f}")
        if not dry_run:
            print(f"제공자 요청 ID {item.request_id or '-'} / 응답 ID {item.response_id or '-'}")
    if not plan.restore_pending and not plan.attempts:
        print("대조할 비용이 없습니다.")
        return 0
    if plan.recovery_required or any(item.active for item in plan.attempts):
        print(
            "작업 전역 보류는 resume-jobs로 해제하고 실행 중인 호출은 종료 후 다시 확인해 주세요."
        )
        return 0 if dry_run else 1
    if dry_run:
        print("읽기 전용 조회입니다. 비용과 작업 상태를 변경하지 않았습니다.")
        return 0

    print("앱 전용으로 확정된 증빙만 사용하세요. API 키·청구서 원문을 입력하지 마세요.")
    print("개별 금액·귀속 월·누락액을 확인할 수 없으면 Ctrl+C로 취소하세요.")
    try:
        backup = plan.backup_month
        months = required_months(plan, backup)
        source = input("전용 프로젝트는 PROJECT, 전용 키는 KEY > ")
        operator = input("확인 담당자 ID > ")
        digest = input("증빙 파일의 SHA-256(소문자) > ")
        amounts = {
            item.attempt_id: _amount(f"{item.attempt_id} 실제 USD(무료 확인 시 0) > ")
            for item in plan.attempts
        }
        totals = {
            month: _amount(f"{month:%Y-%m} 증빙 월 합계 USD(누락액 포함) > ") for month in months
        }
        evidence = CostEvidence(source, operator, digest, backup, amounts, totals)
        adjustments = preview_costs(plan, evidence)
        print("적용 예정 금액(USD)")
        for item in plan.attempts:
            print(f"{item.attempt_id} {item.amount:f} → {amounts[item.attempt_id]:f}")
        for month, delta in adjustments.items():
            print(
                f"{month:%Y-%m} 대조 후 {totals[month] - delta:f} "
                f"+ 별도 조정 {delta:f} = {totals[month]:f}"
            )
        if input("시도별 금액과 월별 중복 없는 차액을 확인했다면 RECONCILE 입력 > ") != "RECONCILE":
            print("비용 확인을 취소했습니다.")
            return 1
        result = confirm_costs(engine, plan, evidence)
    except (ValueError, QuizStorageError) as error:
        reason = {
            "COST_PLAN_CHANGED": "원장이나 날짜가 바뀌었습니다. 다시 조회해 주세요.",
            "COST_TOTAL_MISMATCH": "월 합계가 대조한 비용보다 작습니다.",
            "DUPLICATE_EVIDENCE": "이미 사용한 증빙입니다.",
            "INVALID_BACKUP_MONTH": "백업 월을 확인해 주세요.",
        }.get(getattr(error, "code", None), "증빙과 금액 형식을 확인해 주세요.")
        print(f"비용 확인을 적용하지 않았습니다. {reason}", file=sys.stderr)
        return 1
    print(f"비용 확인 완료 {result}. 학습 작업은 변경하지 않았습니다.")
    return 0


def prepare_restore(engine: Engine, *, backup_month: date | None = None) -> dict[str, int]:
    with Session(engine) as session, session.begin():
        # 발급·API도 관리자 잠금을 먼저 획득하므로 실행 중 권한과 순서가 뒤집히지 않습니다.
        session.scalar(select(AdminCredential.id).with_for_update())
        tokens = session.execute(
            update(KnowledgeImportToken)
            .where(KnowledgeImportToken.revoked_at.is_(None))
            .values(revoked_at=func.clock_timestamp())
        ).rowcount
        scopes = session.execute(
            update(KnowledgeScope).values(
                sync_state="BLOCKED",
                requires_new_revision=True,
                lease_token=None,
                lease_expires_at=None,
                lease_manifest_id=None,
                lease_previous_state=None,
                lease_previous_requires_new_revision=None,
                last_error_code="RESTORE_REQUIRED",
            )
        ).rowcount
        control = _lock_control(session)
        previous_epoch = control.recovery_epoch
        jobs = prepare_generation_restore(session)
        save_restore_window(session, previous_epoch, control.recovery_epoch, backup_month)
        grading_jobs = prepare_grading_restore(session)
        replay_jobs = prepare_replay_restore(session)
    return {
        "revoked_tokens": tokens,
        "blocked_scopes": scopes,
        "blocked_generation_jobs": jobs,
        "blocked_grading_jobs": grading_jobs,
        "blocked_replay_jobs": replay_jobs,
    }


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    if arguments not in (
        ["prepare-restore"],
        ["resume-jobs"],
        ["resume-jobs", "--dry-run"],
        ["reconcile-costs"],
        ["reconcile-costs", "--dry-run"],
    ):
        print(USAGE, file=sys.stderr)
        return 2
    dry_run = arguments[-1] == "--dry-run"
    if os.geteuid() == 0 or (not dry_run and (not sys.stdin.isatty() or not sys.stderr.isatty())):
        print("일반 사용자의 대화형 TTY에서 실행해 주세요.", file=sys.stderr)
        return 1
    database = None
    try:
        settings = load_settings()
        database = Database(settings)
        if database.readiness_code() is not None:
            print("DB·스키마를 준비해 주세요. alembic upgrade head가 필요합니다.", file=sys.stderr)
            return 1
        if arguments[0] == "reconcile-costs":
            return _reconcile(database.engine, dry_run=dry_run)
        if arguments[0] == "resume-jobs":
            return _resume(database.engine, settings, dry_run=dry_run)
        print("웹 앱·작업 실행기가 중지된 복원 대상 DB에서만 실행해 주세요.")
        if (
            input("전체 import 토큰 폐기·scope 차단을 진행하려면 RESTORE를 입력하세요: ")
            != "RESTORE"
        ):
            print("복원 준비를 취소했습니다.")
            return 1
        try:
            value = input("백업 생성 월(서울 YYYY-MM) > ")
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
                raise ValueError
            backup_month = date.fromisoformat(value + "-01")
        except ValueError:
            print("백업 월 형식을 확인해 주세요.", file=sys.stderr)
            return 1
        result = prepare_restore(database.engine, backup_month=backup_month)
        print(
            f"복원 준비 완료: 토큰 {result['revoked_tokens']}개 폐기, "
            f"scope {result['blocked_scopes']}개 차단, "
            f"생성 작업 {result['blocked_generation_jobs']}개·"
            f"채점 작업 {result['blocked_grading_jobs']}개·"
            f"재계산 작업 {result['blocked_replay_jobs']}개 보류."
        )
        print("앱 시작 전 관리자 비밀번호를 재설정하고 필요한 토큰만 새로 발급해 주세요.")
        print("각 scope는 최신 상태를 내보낸 새 revision의 FULL을 가져와야 차단이 해제됩니다.")
        print(
            "학습 전역 보류는 FULL로 해제되지 않습니다. "
            "resume-jobs --dry-run으로 재개 계획을 확인해 주세요."
        )
        return 0
    except KeyboardInterrupt:
        print("\n작업을 취소했습니다. 완료 여부를 확인하고 다시 실행해 주세요.", file=sys.stderr)
        return 130
    except EOFError:
        print("확인을 완료하지 못했습니다. 대화형 TTY에서 다시 실행해 주세요.", file=sys.stderr)
        return 1
    except QuizStorageError as error:
        if error.code == "INVALID_BACKUP_MONTH":
            print("미래의 백업 월은 지정할 수 없습니다.", file=sys.stderr)
            return 1
        print(
            "복구 계획을 적용하지 않았습니다. "
            "상태가 바뀌었거나 재검사가 필요합니다. 다시 조회해 주세요.",
            file=sys.stderr,
        )
        return 1
    except Exception:
        print(
            "복구 작업 실패: 앱을 시작하지 말고 DB·스키마를 확인한 뒤 다시 실행해 주세요.",
            file=sys.stderr,
        )
        return 1
    finally:
        if database is not None:
            database.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
