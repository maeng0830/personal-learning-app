import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import pytest

from personal_learning_app.settings import BACKEND_DIR


@pytest.fixture
def runner(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "test_runner", BACKEND_DIR.parent / "scripts/check-tests.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    directory = tmp_path / "backend/tests/integration"
    directory.mkdir(parents=True)
    (directory / "test_example.py").write_text("def test_example(): pass\n")
    (tmp_path / ".env.test").write_text("fake configuration")
    return module


def config(run):
    return dict(
        name=run.project,
        services=dict(
            app=dict(
                environment=dict(
                    APP_ENV="test",
                    POSTGRES_DB="pla_test_example",
                    APP_ORIGIN="http://localhost:18081",
                    DB_HOST="db",
                    DB_PORT="5432",
                ),
                ports=[dict(host_ip="127.0.0.1", published="18081")],
                volumes=[
                    dict(
                        target="/data/knowledge-export",
                        read_only=True,
                        source=str(run.directory.parent.parent / "test-knowledge-export"),
                    )
                ],
            ),
            db=dict(
                environment=dict(POSTGRES_DB="pla_test_example"),
                volumes=[dict(source="db-data")],
            ),
        ),
        volumes={"db-data": dict(name=run.project + "_db-data")},
    )


@pytest.mark.parametrize(
    "target",
    [
        "tests/integration/test_example.py",
        "tests/integration/test_example.py::test_example",
        "tests/integration/test_example.py::test_example[value with spaces]",
    ],
)
def test_only_explicit_integration_targets_are_accepted(runner, target):
    runner.validate_targets([target])


@pytest.mark.parametrize(
    "targets",
    [
        [],
        ["-k"],
        ["--quick", "--full"],
        ["--quick", "tests/integration/test_example.py"],
        ["--full", "tests/integration/test_example.py"],
        ["tests/test_unit.py"],
        ["tests/integration"],
        ["tests/integration/test_missing.py"],
        ["tests/integration/../test_example.py"],
        ["tests/integration/test_example.py::"],
        ["tests/integration/test_example.py::--help"],
        ["/tests/integration/test_example.py"],
    ],
)
def test_invalid_selection_fails_before_starting_docker(runner, monkeypatch, targets):
    monkeypatch.setattr(
        runner.TestRun, "__init__", lambda *args: pytest.fail("Docker setup reached")
    )
    with pytest.raises(SystemExit) as error:
        runner.main(targets)
    assert error.value.code == 2


def test_target_symlink_cannot_escape_integration_directory(runner):
    (runner.ROOT / "outside.py").write_text("raise RuntimeError('outside')")
    (runner.ROOT / "backend/tests/integration/test_link.py").symlink_to(runner.ROOT / "outside.py")
    with pytest.raises(ValueError):
        runner.validate_targets(["tests/integration/test_link.py"])


@pytest.mark.parametrize("unsafe", ["mode", "symlink"])
def test_result_directory_rejects_unsafe_existing_parent(runner, unsafe):
    directory = runner.ROOT / ".local"
    if unsafe == "mode":
        directory.mkdir(mode=0o755)
    else:
        directory.symlink_to(runner.ROOT, target_is_directory=True)
    with pytest.raises(ValueError):
        runner.TestRun("focused", ["tests/integration/test_example.py"])


@pytest.mark.parametrize(
    "unsafe",
    [
        "environment",
        "database",
        "host",
        "ports",
        "origin",
        "export",
        "secret",
        "approval",
        "app_key",
        "db_key",
        "volume",
        "external",
    ],
)
def test_unsafe_compose_configuration_never_reaches_build_or_cleanup(
    runner, monkeypatch, unsafe, capsys
):
    run = runner.TestRun("full", [])
    value = config(run)
    app, db = value["services"]["app"], value["services"]["db"]
    if unsafe == "environment":
        app["environment"]["APP_ENV"] = "production"
    elif unsafe == "database":
        db["environment"]["POSTGRES_DB"] = "personal_learning"
    elif unsafe == "host":
        app["environment"]["DB_HOST"] = "production-host"
    elif unsafe == "ports":
        db["ports"] = [dict(published="5432")]
    elif unsafe == "origin":
        app["ports"][0]["host_ip"] = "0.0.0.0"
    elif unsafe == "export":
        app["volumes"][0]["source"] = "/private-vault"
    elif unsafe == "secret":
        app["environment"]["POSTGRES_PASSWORD"] = "private-secret"
    elif unsafe == "approval":
        app["environment"]["OPENAI_EXECUTION_APPROVAL"] = "private-secret"
    elif unsafe in {"app_key", "db_key"}:
        (app if unsafe == "app_key" else db)["environment"]["OPENAI_API_KEY"] = "private-secret"
    elif unsafe == "volume":
        value["volumes"]["db-data"]["name"] = "production-data"
    else:
        value["volumes"]["db-data"]["external"] = True

    def call(arguments, **kwargs):
        if arguments[0] == "git":
            return "fake-revision" if "rev-parse" in arguments else ""
        assert arguments[-3:] == ["config", "--format", "json"]
        return json.dumps(value)

    monkeypatch.setattr(run, "call", call)
    with pytest.raises(ValueError), run.step("prepare"):
        run.prepare()
    assert run.finish(1) == 1 and not run.ready
    output = capsys.readouterr()
    assert "private-secret" not in output.out + output.err


def workflow(runner, monkeypatch, *, mode="focused", failure=None, cleanup_failure=False):
    targets = ["tests/integration/test_example.py::test_example"] if mode == "focused" else []
    run = runner.TestRun(mode, targets)
    calls = []

    def call(arguments, **kwargs):
        calls.append(arguments)
        if arguments[0] == "git":
            return "fake-revision" if "rev-parse" in arguments else " M tracked-file"
        if "config" in arguments:
            return json.dumps(config(run))
        if failure == "collect" and "--collect-only" in arguments:
            raise subprocess.CalledProcessError(5, arguments)
        if failure == "build" and arguments[-2:] == ["build", "app"]:
            raise subprocess.CalledProcessError(17, arguments)
        if "--junitxml=/test-results/unit.xml" in arguments:
            (run.directory / "unit.xml").write_text(
                (
                    '<testsuites><testsuite tests="3" failures="1" errors="0" '
                    'skipped="1"/></testsuites>'
                )
                if failure == "unit"
                else (
                    '<testsuites><testsuite tests="2" failures="0" errors="0" '
                    'skipped="0"/></testsuites>'
                )
            )
            if failure == "unit":
                raise subprocess.CalledProcessError(1, arguments)
        if "--junitxml=/test-results/integration.xml" in arguments:
            (run.directory / "integration.xml").write_text(
                '<testsuites><testsuite tests="1" failures="0" errors="0" '
                'skipped="0"/></testsuites>'
            )
        if "down" in arguments and cleanup_failure:
            raise subprocess.CalledProcessError(7, arguments)
        return "same-app-id" if "ps" in arguments else ""

    monkeypatch.setattr(run, "call", call)
    monkeypatch.setattr(run, "check_http", lambda *args: None)

    def create_run(actual_mode, actual_targets):
        assert (actual_mode, actual_targets) == (mode, targets)
        return run

    monkeypatch.setattr(runner, "TestRun", create_run)
    result = runner.main(targets or ["--" + mode])
    return run, calls, result


def test_focused_run_uses_current_build_all_units_and_only_selected_integration(
    runner, monkeypatch
):
    run, calls, result = workflow(runner, monkeypatch)
    assert result == 0
    assert any(c[-2:] == ["build", "app"] for c in calls)
    tests = [c for c in calls if "--durations=10" in c]
    assert len(tests) == 2 and tests[0][-2:] == ["-m", "not integration"]
    assert tests[1][-3:] == ["-m", "integration", run.targets[0]]
    assert not any("scripts/check-database-recovery.py" in c for c in calls)
    assert calls[-1][-3:] == ["down", "--volumes", "--remove-orphans"]
    report = json.loads((run.directory / "summary.json").read_text())
    assert report["dirty"] and report["mode"] == "focused"
    assert report["pytest"]["unit"]["passed"] == 2
    assert all(step["seconds"] >= 0 and step["exit_code"] == 0 for step in report["steps"])
    assert stat.S_IMODE((run.directory / "summary.json").stat().st_mode) == 0o600


@pytest.mark.parametrize("failure", [None, "unit"])
def test_quick_builds_and_runs_static_and_unit_without_database(runner, monkeypatch, failure):
    run, calls, result = workflow(runner, monkeypatch, mode="quick", failure=failure)
    assert result == (1 if failure else 0)
    assert run.report["mode"] == "quick"
    assert [step["name"] for step in run.report["steps"]] == [
        "prepare",
        "build",
        "static",
        "unit",
        "cleanup",
    ]
    assert any("ruff" in c for c in calls)
    assert [c[-2:] for c in calls if "pytest" in c] == [["-m", "not integration"]]
    assert not any("up" in c for c in calls)
    assert calls[-1][-3:] == ["down", "--volumes", "--remove-orphans"]


def test_full_run_keeps_runtime_reconnect_and_actual_backup_checks(runner, monkeypatch):
    run, calls, result = workflow(runner, monkeypatch, mode="full")
    assert result == 0 and run.project.startswith("pla-test-runtime-")
    assert any(c[-3:] == ["alembic", "upgrade", "head"] for c in calls)
    assert any(c[-4:] == ["stop", "--timeout", "5", "db"] for c in calls)
    waits = [c[-2] for c in calls if "--wait-timeout" in c and c[-1] == "db"]
    assert waits == ["60", "120"]
    assert any(
        c == ["python3", "scripts/check-database-recovery.py", "--project", run.project]
        for c in calls
    )
    assert all(run.project in c for c in calls if c[0] == "docker")


@pytest.mark.parametrize("failure,expected", [("collect", 5), ("build", 17), ("unit", 1)])
def test_failed_step_preserves_exit_code_stops_following_steps_and_cleans_own_project(
    runner, monkeypatch, failure, expected
):
    run, calls, result = workflow(runner, monkeypatch, failure=failure)
    assert result == expected
    assert not any("up" in c for c in calls)
    assert calls[-1][-3:] == ["down", "--volumes", "--remove-orphans"]
    report = json.loads((run.directory / "summary.json").read_text())
    assert report["exit_code"] == expected
    assert next(s for s in report["steps"] if s["name"] == failure)["exit_code"] == expected
    if failure == "unit":
        assert report["pytest"]["unit"] == dict(tests=3, passed=1, failures=1, errors=0, skipped=1)


@pytest.mark.parametrize("failure,expected", [(None, 1), ("build", 17)])
def test_cleanup_failure_cannot_hide_original_failure_or_report_success(
    runner, monkeypatch, failure, expected, capsys
):
    run, calls, result = workflow(runner, monkeypatch, failure=failure, cleanup_failure=True)
    assert result == expected
    assert "PASS: focused checks completed" not in capsys.readouterr().out
    assert run.report["steps"][-1]["exit_code"] == 7


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_interrupt_records_signal_status_and_cleans_own_project(runner, monkeypatch, signum):
    run = runner.TestRun("focused", ["tests/integration/test_example.py"])
    run.ready = True
    calls = []

    def execute():
        with run.step("integration"):
            runner.interrupt(signum, None)

    monkeypatch.setattr(run, "execute", execute)
    monkeypatch.setattr(run, "dc", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(runner, "TestRun", lambda *args: run)
    assert runner.main(run.targets) == 128 + signum
    assert calls == [("down", "--volumes", "--remove-orphans")]


def test_child_command_uses_no_shell_and_preserves_nonzero_status(runner):
    run = runner.TestRun("full", [])
    assert run.call([sys.executable, "-c", "print('literal')"], capture=True).strip() == "literal"
    with pytest.raises(subprocess.CalledProcessError) as error:
        run.call([sys.executable, "-c", "raise SystemExit(19)"])
    assert error.value.returncode == 19


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_interrupt_reaches_real_child_before_owned_project_cleanup(runner, monkeypatch, signum):
    run = runner.TestRun("focused", ["tests/integration/test_example.py"])
    run.ready = True
    program = """
import signal
from pathlib import Path

def stop(signum, frame):
    Path('child-stopped').write_text('stopped')
    raise SystemExit(0)

signal.signal(signal.SIGINT, stop)
Path('child-ready').touch()
while True:
    signal.pause()
"""

    def execute():
        with run.step("integration"):
            run.call([sys.executable, "-c", program], timeout=10)

    def interrupt_when_ready():
        deadline = monotonic() + 5
        while not (runner.ROOT / "child-ready").exists():
            assert monotonic() < deadline
            sleep(0.01)
        os.kill(os.getpid(), signum)

    def cleanup(*args, **kwargs):
        assert args == ("down", "--volumes", "--remove-orphans")
        assert (runner.ROOT / "child-stopped").read_text() == "stopped"

    monkeypatch.setattr(run, "execute", execute)
    monkeypatch.setattr(run, "dc", cleanup)
    monkeypatch.setattr(runner, "TestRun", lambda *args: run)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(interrupt_when_ready)
        assert runner.main(run.targets) == 128 + signum
        future.result(timeout=5)
