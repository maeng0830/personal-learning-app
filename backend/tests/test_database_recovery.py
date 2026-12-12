import importlib.util
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from personal_learning_app.settings import BACKEND_DIR


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "manage_db", BACKEND_DIR.parent / "scripts/manage-db.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "BACKUP_DIR", tmp_path / "private" / "backups")
    return module


def test_backup_publishes_private_custom_archive_and_preserves_previous(recovery, monkeypatch):
    def dump(command, *, stdout):
        assert command[-5:] == ["-T", "db", "sh", "-ec", recovery.DUMP]
        stdout.write(b"PGDMP-test-content")

    monkeypatch.setattr(recovery, "run", dump)
    first = recovery.backup(Path(".env"), "personal-learning-app")
    second = recovery.backup(Path(".env"), "personal-learning-app")
    assert first != second
    for path in (first, second):
        assert path.read_bytes() == b"PGDMP-test-content"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(first.parent.stat().st_mode) == 0o700
    assert not list(first.parent.glob(".incomplete-*"))


@pytest.mark.parametrize("failure", ["dump", "format", "publish"])
def test_failed_backup_removes_partial_and_never_overwrites(recovery, monkeypatch, failure):
    recovery.BACKUP_DIR.mkdir(parents=True)
    recovery.BACKUP_DIR.chmod(0o700)
    recovery.BACKUP_DIR.parent.chmod(0o700)
    previous = recovery.BACKUP_DIR / "previous.dump"
    previous.write_bytes(b"original")

    def dump(command, *, stdout):
        stdout.write(b"invalid" if failure == "format" else b"PGDMP-partial")
        if failure == "dump":
            raise subprocess.CalledProcessError(1, command, stderr=b"private SQL")

    monkeypatch.setattr(recovery, "run", dump)
    if failure == "publish":
        monkeypatch.setattr(recovery.os, "link", lambda *args: (_ for _ in ()).throw(OSError()))
    with pytest.raises((subprocess.CalledProcessError, ValueError, OSError)):
        recovery.backup(Path(".env"), "personal-learning-app")
    assert list(recovery.BACKUP_DIR.iterdir()) == [previous]
    assert previous.read_bytes() == b"original"


@pytest.mark.parametrize("unsafe", ["permissions", "symlink"])
def test_backup_rejects_unsafe_directory(recovery, tmp_path, unsafe):
    if unsafe == "permissions":
        recovery.BACKUP_DIR.parent.mkdir(mode=0o755)
    else:
        recovery.BACKUP_DIR.parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        recovery.backup(Path(".env"), "personal-learning-app")


@pytest.mark.parametrize("unsafe", ["permissions", "symlink", "format", "fifo"])
def test_restore_rejects_unsafe_input_before_docker(recovery, monkeypatch, tmp_path, unsafe):
    archive = tmp_path / "input.dump"
    archive.write_bytes(b"PGDMP-content")
    archive.chmod(0o600)
    if unsafe == "permissions":
        archive.chmod(0o644)
    elif unsafe == "symlink":
        link = tmp_path / "link.dump"
        link.symlink_to(archive)
        archive = link
    elif unsafe == "format":
        archive.write_bytes(b"invalid")
    else:
        archive.unlink()
        os.mkfifo(archive, 0o600)

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid input must not reach Docker")

    monkeypatch.setattr(recovery, "run", forbidden)
    with pytest.raises((ValueError, OSError)):
        recovery.restore(Path(".env"), archive)


@pytest.mark.parametrize("collision", ["volume", "container", None])
def test_restore_only_targets_new_project_and_stops_failed_database(
    recovery, monkeypatch, tmp_path, collision
):
    archive = tmp_path / "input.dump"
    archive.write_bytes(b"PGDMP-content")
    archive.chmod(0o600)
    project = "pla-restore-" + "a" * 32
    monkeypatch.setattr(recovery, "uuid4", lambda: SimpleNamespace(hex="a" * 32))
    calls = []

    def execute(command, **kwargs):
        calls.append(command)
        if command[:3] == ["docker", "volume", "ls"]:
            return SimpleNamespace(
                stdout=(project + "_db-data\n").encode() if collision == "volume" else b""
            )
        assert command[command.index("-p") + 1] == project
        if "ps" in command:
            return SimpleNamespace(stdout=b"existing\n" if collision == "container" else b"")
        if command[-1] == recovery.RESTORE:
            assert os.lseek(kwargs["stdin"].fileno(), 0, os.SEEK_CUR) == 0
            assert kwargs["stdin"].read() == b"PGDMP-content"
            assert "--single-transaction" in command[-1]
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(stdout=b"")

    monkeypatch.setattr(recovery, "run", execute)
    with pytest.raises(ValueError if collision else subprocess.CalledProcessError):
        recovery.restore(Path(".env"), archive)
    if collision:
        assert not any("up" in command for command in calls)
    else:
        assert calls[-1][-4:] == ["stop", "--timeout", "5", "db"]
        assert not any("app" in command for command in calls)


def test_cli_hides_subprocess_errors(recovery, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["manage-db.py", "backup"])

    def fail(*args):
        raise subprocess.CalledProcessError(1, ["secret-argument"], stderr=b"private SQL/password")

    monkeypatch.setattr(recovery, "backup", fail)
    assert recovery.main() == 1
    output = capsys.readouterr()
    assert "작업 실패" in output.err
    assert "secret-argument" not in output.err
    assert "private SQL/password" not in output.err


def test_restore_cli_does_not_accept_existing_project(recovery, monkeypatch):
    monkeypatch.setattr(
        "sys.argv", ["manage-db.py", "restore", "input.dump", "--project", "personal-learning-app"]
    )
    with pytest.raises(SystemExit) as error:
        recovery.main()
    assert error.value.code == 2


def test_restore_guidance_orders_migration_preparation_and_password_reset(
    recovery, monkeypatch, capsys
):
    monkeypatch.setattr("sys.argv", ["manage-db.py", "restore", "input.dump"])
    monkeypatch.setattr(recovery, "restore", lambda *_: "pla-restore-example")
    assert recovery.main() == 0
    output = capsys.readouterr().out
    assert output.index("build app") < output.index("alembic upgrade head")
    assert output.index("alembic upgrade head") < output.index("recovery prepare-restore")
    assert output.index("recovery prepare-restore") < output.index("admin reset-password")
    assert output.index("admin reset-password") < output.index("recovery resume-jobs --dry-run")
    assert [
        line.split("personal_learning_app.recovery ")[1]
        for line in output.splitlines()
        if "personal_learning_app.recovery " in line
    ] == [
        "prepare-restore",
        "resume-jobs --dry-run",
        "reconcile-costs --dry-run",
        "resume-jobs --dry-run",
        "resume-jobs",
        "reconcile-costs --dry-run",
        "reconcile-costs",
    ]
    assert output.index("복원 점검만") < output.index("resume-jobs --dry-run")
    assert output.index("reconcile-costs --dry-run") < output.index("실제 복구에서만")
    assert output.rindex("reconcile-costs") < output.index("down --volumes")
    commands = [line for line in output.splitlines() if line.startswith("docker compose")]
    assert all("-p pla-restore-example" in line for line in commands)
    assert not any(" up " in line or " -T " in line for line in commands)
