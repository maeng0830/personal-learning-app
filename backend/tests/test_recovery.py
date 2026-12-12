from datetime import date
from io import StringIO
from unittest.mock import Mock
from uuid import UUID

import pytest

from personal_learning_app import recovery
from personal_learning_app.quiz_storage import QuizStorageError
from personal_learning_app.recovery_jobs import RecoveryDecision, RecoveryPlan


@pytest.fixture
def terminal(monkeypatch):
    def configure():
        monkeypatch.setattr(recovery.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(recovery.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(recovery.sys.stderr, "isatty", lambda: True)
        database = Mock()
        database.readiness_code.return_value = None
        monkeypatch.setattr(recovery, "load_settings", Mock())
        monkeypatch.setattr(recovery, "Database", Mock(return_value=database))
        prepare = Mock(
            return_value={
                "revoked_tokens": 2,
                "blocked_scopes": 3,
                "blocked_generation_jobs": 1,
                "blocked_grading_jobs": 1,
                "blocked_replay_jobs": 1,
            }
        )
        monkeypatch.setattr(recovery, "prepare_restore", prepare)
        return database, prepare

    return configure


@pytest.mark.parametrize("arguments", [[], ["unknown"], ["prepare-restore", "private-value"]])
def test_bad_arguments_are_rejected_without_echo_or_db(monkeypatch, capsys, arguments):
    loader = Mock()
    monkeypatch.setattr(recovery, "load_settings", loader)
    assert recovery.main(arguments) == 2
    loader.assert_not_called()
    assert "private-value" not in capsys.readouterr().err


def test_piped_confirmation_is_rejected_before_db(monkeypatch):
    monkeypatch.setattr(recovery.sys, "stdin", StringIO("RESTORE\n"))
    loader = Mock()
    monkeypatch.setattr(recovery, "load_settings", loader)
    assert recovery.main(["prepare-restore"]) == 1
    loader.assert_not_called()


def test_root_is_rejected_before_db(terminal, monkeypatch):
    terminal()
    monkeypatch.setattr(recovery.os, "geteuid", lambda: 0)
    assert recovery.main(["prepare-restore"]) == 1
    recovery.load_settings.assert_not_called()


def test_unready_database_prevents_confirmation_and_writes(terminal, monkeypatch):
    database, prepare = terminal()
    database.readiness_code.return_value = "SCHEMA_NOT_READY"
    prompt = Mock()
    monkeypatch.setattr("builtins.input", prompt)
    assert recovery.main(["prepare-restore"]) == 1
    prompt.assert_not_called()
    prepare.assert_not_called()
    database.engine.dispose.assert_called_once()


def test_cancel_does_not_modify_database(terminal, monkeypatch):
    database, prepare = terminal()
    monkeypatch.setattr("builtins.input", lambda _: "cancel")
    assert recovery.main(["prepare-restore"]) == 1
    prepare.assert_not_called()
    database.engine.dispose.assert_called_once()


@pytest.mark.parametrize(
    "failure,code", [(EOFError(), 1), (KeyboardInterrupt(), 130), (RuntimeError("private SQL"), 1)]
)
def test_confirmation_errors_are_safe_and_close_db(terminal, monkeypatch, capsys, failure, code):
    database, prepare = terminal()
    monkeypatch.setattr("builtins.input", Mock(side_effect=failure))
    assert recovery.main(["prepare-restore"]) == code
    prepare.assert_not_called()
    database.engine.dispose.assert_called_once()
    assert "private SQL" not in capsys.readouterr().err


def test_database_failure_never_reports_success(terminal, monkeypatch, capsys):
    database, prepare = terminal()
    prepare.side_effect = RuntimeError("private SQL/token")
    monkeypatch.setattr("builtins.input", Mock(side_effect=["RESTORE", "2026-01"]))
    assert recovery.main(["prepare-restore"]) == 1
    output = capsys.readouterr()
    assert "복원 준비 완료" not in output.out
    assert "앱을 시작하지 말고" in output.err and "private SQL/token" not in output.err
    database.engine.dispose.assert_called_once()


def test_success_reports_all_job_counts(terminal, monkeypatch, capsys):
    database, prepare = terminal()
    monkeypatch.setattr("builtins.input", Mock(side_effect=["RESTORE", "2026-01"]))
    assert recovery.main(["prepare-restore"]) == 0
    prepare.assert_called_once_with(database.engine, backup_month=date(2026, 1, 1))
    assert "생성 작업 1개·채점 작업 1개·재계산 작업 1개 보류" in capsys.readouterr().out
    database.engine.dispose.assert_called_once()


@pytest.fixture
def resume_terminal(terminal, monkeypatch, capsys):
    def configure():
        database, _ = terminal()
        plan = RecoveryPlan(
            UUID(int=1),
            True,
            (
                RecoveryDecision(
                    "GRADING",
                    UUID(int=2),
                    "BLOCKED_BY_RECOVERY",
                    "RUNNING",
                    "WAIT",
                    "LATEST_FULL_REQUIRED",
                ),
            ),
            "private-fingerprint",
        )
        monkeypatch.setattr(recovery, "plan_recovery", Mock(return_value=plan))
        monkeypatch.setattr(recovery, "resume_recovery", Mock())
        return database, plan

    return configure


def test_dry_run_allows_non_tty_and_never_confirms_or_writes(resume_terminal, monkeypatch, capsys):
    database, plan = resume_terminal()
    monkeypatch.setattr(recovery.sys, "stdin", StringIO("RESUME\n"))
    monkeypatch.setattr(recovery.sys.stderr, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("no input")))
    assert recovery.main(["resume-jobs", "--dry-run"]) == 0
    recovery.resume_recovery.assert_not_called()
    output = capsys.readouterr().out
    assert str(plan.epoch) in output and "LATEST_FULL_REQUIRED" in output
    assert "private-fingerprint" not in output
    database.engine.dispose.assert_called_once()


@pytest.mark.parametrize("answer,expected", [("cancel", 1), ("RESUME", 0)])
def test_resume_requires_exact_confirmation(resume_terminal, monkeypatch, answer, expected):
    database, plan = resume_terminal()
    monkeypatch.setattr("builtins.input", lambda _: answer)
    assert recovery.main(["resume-jobs"]) == expected
    if expected == 0:
        recovery.resume_recovery.assert_called_once_with(
            database.engine, plan, recovery.load_settings()
        )
    else:
        recovery.resume_recovery.assert_not_called()


def test_stale_plan_is_safe_failure(resume_terminal, monkeypatch, capsys):
    resume_terminal()
    recovery.resume_recovery.side_effect = QuizStorageError("RECOVERY_PLAN_CHANGED")
    monkeypatch.setattr("builtins.input", lambda _: "RESUME")
    assert recovery.main(["resume-jobs"]) == 1
    output = capsys.readouterr()
    assert "적용 완료" not in output.out and "다시 조회" in output.err


def test_no_recovery_history_does_not_confirm_or_write(resume_terminal, monkeypatch):
    resume_terminal()
    recovery.plan_recovery.return_value = RecoveryPlan(None, False, (), "hidden")
    monkeypatch.setattr("builtins.input", Mock(side_effect=AssertionError("no confirmation")))
    assert recovery.main(["resume-jobs"]) == 0
    recovery.resume_recovery.assert_not_called()


@pytest.mark.parametrize("arguments", [["resume-jobs"], ["resume-jobs", "--dry-run"]])
def test_root_cannot_resume_or_plan(resume_terminal, monkeypatch, arguments):
    resume_terminal()
    monkeypatch.setattr(recovery.os, "geteuid", lambda: 0)
    assert recovery.main(arguments) == 1
    recovery.plan_recovery.assert_not_called()
