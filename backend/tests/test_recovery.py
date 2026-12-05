from io import StringIO
from unittest.mock import Mock

import pytest

from personal_learning_app import recovery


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
    monkeypatch.setattr("builtins.input", lambda _: "RESTORE")
    assert recovery.main(["prepare-restore"]) == 1
    output = capsys.readouterr()
    assert "복원 준비 완료" not in output.out
    assert "앱을 시작하지 말고" in output.err and "private SQL/token" not in output.err
    database.engine.dispose.assert_called_once()


def test_success_reports_all_job_counts(terminal, monkeypatch, capsys):
    database, prepare = terminal()
    monkeypatch.setattr("builtins.input", lambda _: "RESTORE")
    assert recovery.main(["prepare-restore"]) == 0
    prepare.assert_called_once_with(database.engine)
    assert "생성 작업 1개·채점 작업 1개·재계산 작업 1개 보류" in capsys.readouterr().out
    database.engine.dispose.assert_called_once()
