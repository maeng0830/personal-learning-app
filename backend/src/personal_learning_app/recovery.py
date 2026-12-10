"""웹 앱을 시작하기 전 복원 대상 DB의 가져오기 권한과 출제 상태를 차단합니다."""

import os
import sys

from sqlalchemy import func, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from personal_learning_app.auth import AdminCredential
from personal_learning_app.db import Database
from personal_learning_app.knowledge_models import KnowledgeImportToken, KnowledgeScope
from personal_learning_app.learning_replay_storage import prepare_replay_restore
from personal_learning_app.quiz_grading_storage import prepare_grading_restore
from personal_learning_app.quiz_storage import QuizStorageError, prepare_generation_restore
from personal_learning_app.recovery_jobs import plan_recovery, resume_recovery
from personal_learning_app.settings import load_settings

USAGE = "사용법: python -m personal_learning_app.recovery {prepare-restore|resume-jobs [--dry-run]}"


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
    print(
        "복구 계획 적용 완료: 개별 보류 사유를 확인해 주세요. 생성은 오늘 화면 POST가 필요합니다."
    )
    return 0


def prepare_restore(engine: Engine) -> dict[str, int]:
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
        jobs = prepare_generation_restore(session)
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
    if arguments not in (["prepare-restore"], ["resume-jobs"], ["resume-jobs", "--dry-run"]):
        print(USAGE, file=sys.stderr)
        return 2
    dry_run = arguments == ["resume-jobs", "--dry-run"]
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
        if arguments[0] == "resume-jobs":
            return _resume(database.engine, settings, dry_run=dry_run)
        print("웹 앱·작업 실행기가 중지된 복원 대상 DB에서만 실행해 주세요.")
        if (
            input("전체 import 토큰 폐기·scope 차단을 진행하려면 RESTORE를 입력하세요: ")
            != "RESTORE"
        ):
            print("복원 준비를 취소했습니다.")
            return 1
        result = prepare_restore(database.engine)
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
    except QuizStorageError:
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
