from io import StringIO
from unittest.mock import Mock

import pytest

from personal_learning_app import admin


@pytest.fixture
def terminal(monkeypatch):
    def configure():
        # pytest가 테스트 실행 단계의 출력 스트림을 구성한 뒤 TTY를 모의합니다.
        monkeypatch.setattr(admin.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(admin.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(admin.sys.stderr, "isatty", lambda: True)
        database = Mock()
        database.readiness_code.return_value = None
        monkeypatch.setattr(admin, "load_settings", Mock())
        monkeypatch.setattr(admin, "Database", Mock(return_value=database))
        return database

    return configure


def test_non_tty_is_rejected_before_settings_or_password_input(monkeypatch, capsys):
    monkeypatch.setattr(admin.sys, "stdin", StringIO("private-password\n"))
    loader = Mock()
    monkeypatch.setattr(admin, "load_settings", loader)
    assert admin.main(["init"]) == 1
    loader.assert_not_called()
    assert "private-password" not in capsys.readouterr().err


def test_unsupported_password_argument_is_not_echoed(capsys):
    assert admin.main(["init", "private-password"]) == 2
    assert "private-password" not in capsys.readouterr().err


def test_init_requires_matching_hidden_input(terminal, monkeypatch, capsys):
    terminal = terminal()
    monkeypatch.setattr(admin.getpass, "getpass", Mock(side_effect=["a" * 15, "b" * 15]))
    initialize = Mock()
    monkeypatch.setattr(admin, "initialize_admin", initialize)
    assert admin.main(["init"]) == 1
    initialize.assert_not_called()
    terminal.engine.dispose.assert_called_once()
    assert "a" * 15 not in capsys.readouterr().err


def test_cancelled_reset_does_not_read_password_or_write(terminal, monkeypatch):
    terminal()
    monkeypatch.setattr("builtins.input", lambda _: "cancel")
    hidden_input = Mock()
    monkeypatch.setattr(admin.getpass, "getpass", hidden_input)
    reset = Mock()
    monkeypatch.setattr(admin, "reset_password", reset)
    assert admin.main(["reset-password"]) == 1
    hidden_input.assert_not_called()
    reset.assert_not_called()


def test_failed_readiness_prevents_password_input(terminal, monkeypatch):
    terminal = terminal()
    terminal.readiness_code.return_value = "SCHEMA_NOT_READY"
    hidden_input = Mock()
    monkeypatch.setattr(admin.getpass, "getpass", hidden_input)
    assert admin.main(["init"]) == 1
    hidden_input.assert_not_called()


def test_getpass_echo_fallback_is_rejected(terminal, monkeypatch):
    terminal()

    def unsafe_input(*args, **kwargs):
        admin.warnings.warn("Password input may be echoed", admin.getpass.GetPassWarning)
        pytest.fail("getpass fallback must stop before reading unhidden input")

    monkeypatch.setattr(admin.getpass, "getpass", unsafe_input)
    initialize = Mock()
    monkeypatch.setattr(admin, "initialize_admin", initialize)
    assert admin.main(["init"]) == 1
    initialize.assert_not_called()


@pytest.mark.parametrize(
    "failure, expected",
    [(EOFError(), 1), (KeyboardInterrupt(), 130), (RuntimeError("private-password"), 1)],
)
def test_input_errors_are_sanitized_and_connection_is_closed(
    terminal, monkeypatch, capsys, failure, expected
):
    terminal = terminal()
    monkeypatch.setattr(admin.getpass, "getpass", Mock(side_effect=failure))
    assert admin.main(["init"]) == expected
    terminal.engine.dispose.assert_called_once()
    assert "private-password" not in capsys.readouterr().err
