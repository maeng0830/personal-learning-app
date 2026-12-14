"""현재 작업 트리의 전체·집중·경량 검증을 실행하고 시간·결과를 기록합니다."""

import argparse
import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_PROBE = """
import errno
import os
from pathlib import Path
from uuid import uuid4
assert os.geteuid() != 0, 'Application must not run as root'
assert 'POSTGRES_PASSWORD' not in os.environ
target = Path('/data/knowledge-export') / ('write-probe-' + uuid4().hex)
try:
    with target.open('x'):
        pass
except OSError as error:
    assert error.errno == errno.EROFS, 'Export mount must be read-only'
else:
    target.unlink()
    raise AssertionError('Export mount was writable')
print('PASS: non-root app and read-only export')
"""


class Interrupted(KeyboardInterrupt):
    def __init__(self, signum):
        self.signum = signum


def exit_code(error):
    if isinstance(error, subprocess.CalledProcessError):
        return error.returncode if error.returncode > 0 else 128 - error.returncode
    if isinstance(error, Interrupted):
        return 128 + error.signum
    return 130 if isinstance(error, KeyboardInterrupt) else 1


def interrupt(signum, frame):
    raise Interrupted(signum)


def validate_targets(targets):
    if not targets:
        raise ValueError("통합 테스트 파일 또는 node ID를 하나 이상 지정해 주세요.")
    for target in targets:
        name, *nodes = target.split("::")
        path = Path(name)
        expected = Path("tests/integration")
        if (
            not path.is_relative_to(expected)
            or path.suffix != ".py"
            or not path.name.startswith("test_")
            or ".." in path.parts
            or any(not node or node.startswith("-") for node in nodes)
            or not (ROOT / "backend" / path).is_file()
            or not (ROOT / "backend" / path)
            .resolve()
            .is_relative_to((ROOT / "backend/tests/integration").resolve())
        ):
            raise ValueError("tests/integration 아래의 테스트 파일 또는 node ID가 필요합니다.")


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("검증 산출물 디렉터리는 현재 사용자 소유의 비공개 디렉터리여야 합니다.")


class TestRun:
    def __init__(self, mode, targets):
        self.mode = mode
        self.targets = targets
        kind = "runtime" if mode == "full" else mode
        self.project = f"pla-test-{kind}-{uuid4().hex}"
        self.command = [
            "docker",
            "compose",
            "--env-file",
            ".env.test",
            "-p",
            self.project,
            "-f",
            "compose.yaml",
            "-f",
            "compose.test.yaml",
        ]
        for path in (ROOT / ".local", ROOT / ".local/test-results"):
            private_directory(path)
        self.directory = ROOT / ".local/test-results" / self.project
        self.directory.mkdir(mode=0o700)
        self.started = time.monotonic()
        self.ready = False
        self.report = dict(
            mode=mode,
            project=self.project,
            targets=targets,
            host_python=sys.version.split()[0],
            steps=[],
            pytest={},
            build="current-worktree; cache details are in Docker build output",
        )

    def call(self, arguments, *, capture=False, input=None, timeout=None):
        environment = os.environ | {
            "BUILDKIT_PROGRESS": "plain",
            "COMPOSE_ANSI": "never",
            "COMPOSE_PROGRESS": "plain",
        }
        with subprocess.Popen(
            arguments,
            cwd=ROOT,
            env=environment,
            start_new_session=True,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            text=True,
        ) as process:
            try:
                output, _ = process.communicate(input, timeout=timeout)
            except (KeyboardInterrupt, subprocess.TimeoutExpired):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGINT)
                try:
                    process.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()
                raise
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, arguments)
            return output

    def dc(self, *arguments, **kwargs):
        return self.call(self.command + list(arguments), **kwargs)

    @contextlib.contextmanager
    def step(self, name):
        started = time.monotonic()
        result = 0
        print(f"START: {name}", flush=True)
        try:
            yield
        except BaseException as error:
            result = exit_code(error)
            raise
        finally:
            seconds = round(time.monotonic() - started, 3)
            self.report["steps"].append(dict(name=name, seconds=seconds, exit_code=result))
            print(f"TIME: {name} {seconds:.3f}s exit={result}", flush=True)

    def prepare(self):
        revision = self.call(["git", "rev-parse", "HEAD"], capture=True).strip()
        dirty = bool(self.call(["git", "status", "--porcelain"], capture=True))
        self.report.update(revision=revision, dirty=dirty)
        print(f"RUN: {self.project} revision={revision} dirty={dirty}", flush=True)
        if not (ROOT / ".env.test").exists():
            self.call(["python3", "scripts/init-local-env.py", "--test"])
        config = json.loads(self.dc("config", "--format", "json", capture=True))
        app, db = config["services"]["app"], config["services"]["db"]
        export = next(v for v in app["volumes"] if v["target"] == "/data/knowledge-export")
        if not (
            config["name"] == self.project
            and app["environment"]["APP_ENV"] == "test"
            and app["environment"]["POSTGRES_DB"].startswith("pla_test_")
            and app["environment"]["DB_HOST"] == "db"
            and str(app["environment"]["DB_PORT"]) == "5432"
            and db["environment"]["POSTGRES_DB"] == app["environment"]["POSTGRES_DB"]
            and not db.get("ports")
            and app["ports"][0]["host_ip"] == "127.0.0.1"
            and app["ports"][0]["published"] == "18081"
            and app["environment"]["APP_ORIGIN"] == "http://localhost:18081"
            and "POSTGRES_PASSWORD" not in app["environment"]
            and not app["environment"].get("OPENAI_API_KEY")
            and "OPENAI_API_KEY" not in db["environment"]
            and not app["environment"].get("OPENAI_EXECUTION_APPROVAL")
            and "OPENAI_EXECUTION_APPROVAL" not in db["environment"]
            and export["read_only"]
            and Path(export["source"]).resolve()
            == (ROOT / ".local/test-knowledge-export").resolve()
            and db["volumes"][0]["source"] == "db-data"
            and config["volumes"]["db-data"]["name"] == self.project + "_db-data"
            and not config["volumes"]["db-data"].get("external")
        ):
            raise ValueError("격리 테스트 설정을 확인하지 못했습니다.")
        self.ready = True

    def pytest(self, name, arguments):
        with self.step(name):
            completed = False
            try:
                self.dc(
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "--volume",
                    f"{self.directory}:/test-results",
                    "app",
                    "python",
                    "-m",
                    "pytest",
                    "-q",
                    "-ra",
                    "--durations=10",
                    f"--junitxml=/test-results/{name}.xml",
                    *arguments,
                )
                completed = True
            finally:
                path = self.directory / f"{name}.xml"
                try:
                    suites = ET.parse(path).getroot()
                    path.chmod(0o600)
                    totals = {
                        key: sum(int(suite.get(key, 0)) for suite in suites.iter("testsuite"))
                        for key in ("tests", "failures", "errors", "skipped")
                    }
                    totals["passed"] = totals["tests"] - sum(
                        totals[key] for key in ("failures", "errors", "skipped")
                    )
                    self.report["pytest"][name] = totals
                except (OSError, ET.ParseError, ValueError):
                    self.report["pytest"][name] = dict(report_available=False)
                    if completed:
                        raise

    def execute(self):
        with self.step("prepare"):
            self.prepare()
        with self.step("build"):
            self.dc("build", "app")
        if self.mode == "focused":
            print("SELECTED: " + " ".join(self.targets), flush=True)
            with self.step("collect"):
                self.dc(
                    "run",
                    "--rm",
                    "--no-deps",
                    "-T",
                    "app",
                    "python",
                    "-m",
                    "pytest",
                    "--collect-only",
                    "-q",
                    "-m",
                    "integration",
                    *self.targets,
                )
        with self.step("static"):
            for arguments in (
                ["check", "--config", "pyproject.toml", "src", "tests", "migrations"],
                ["format", "--check", "src", "tests", "migrations"],
                [
                    "check",
                    "--config",
                    "pyproject.toml",
                    "--target-version",
                    "py310",
                    "/app/scripts",
                ],
                [
                    "format",
                    "--check",
                    "--config",
                    "pyproject.toml",
                    "--target-version",
                    "py310",
                    "/app/scripts",
                ],
            ):
                self.dc("run", "--rm", "--no-deps", "-T", "app", "python", "-m", "ruff", *arguments)
        self.pytest("unit", ["-m", "not integration"])
        if self.mode == "quick":
            return
        with self.step("database_start"):
            self.dc("up", "-d", "--wait", "--wait-timeout", "60", "db")
        self.pytest("integration", ["-m", "integration", *self.targets])
        if self.mode == "full":
            with self.step("runtime"):
                self.dc("run", "--rm", "--no-deps", "-T", "app", "alembic", "upgrade", "head")
                self.dc("up", "-d", "--wait", "--wait-timeout", "60", "app")
                for code, path in (
                    (200, "/"),
                    (200, "/health/live"),
                    (200, "/health/ready"),
                    (404, "/api/v1/not-implemented"),
                    (404, "/assets/missing.js"),
                ):
                    self.check_http(code, path)
                self.dc("exec", "-T", "app", "python", "-", input=RUNTIME_PROBE)
            with self.step("database_reconnect"):
                before = self.dc("ps", "-q", "app", capture=True)
                self.dc("stop", "--timeout", "5", "db")
                self.check_http(503, "/health/ready")
                self.check_http(200, "/health/live")
                # 통합 테스트 직후 강제 중단된 PostgreSQL의 파일 동기화 시간을 포함합니다.
                self.dc("up", "-d", "--wait", "--wait-timeout", "120", "db")
                self.check_http(200, "/health/ready")
                if self.dc("ps", "-q", "app", capture=True) != before:
                    raise ValueError("App restarted during DB recovery")
            with self.step("backup_restore"):
                self.call(
                    ["python3", "scripts/check-database-recovery.py", "--project", self.project]
                )

    def check_http(self, expected, path):
        actual = None
        for _ in range(20):
            try:
                with urllib.request.urlopen("http://localhost:18081" + path, timeout=4) as response:
                    actual = response.status
            except urllib.error.HTTPError as error:
                actual = error.code
            except (urllib.error.URLError, TimeoutError):
                actual = None
            if actual == expected:
                print(f"PASS: {path} -> {actual}", flush=True)
                return
            time.sleep(0.25)
        raise ValueError(f"Unexpected HTTP status for {path}: {actual}; expected {expected}")

    def finish(self, result):
        if self.ready:
            try:
                with self.step("cleanup"):
                    self.dc("down", "--volumes", "--remove-orphans", timeout=30)
            except Exception:
                print("검증 리소스 정리에 실패했습니다.", file=sys.stderr)
                result = result or 1
        self.report.update(exit_code=result, seconds=round(time.monotonic() - self.started, 3))
        destination = self.directory / "summary.json"
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(self.report, stream, ensure_ascii=False, indent=2)
        print(f"RESULT: {destination.relative_to(ROOT)} exit={result}", flush=True)
        if not result:
            print(
                "PASS: all runtime checks completed."
                if self.mode == "full"
                else f"PASS: {self.mode} checks completed; full runtime checks were not executed.",
                flush=True,
            )
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.set_defaults(mode="focused")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--full", dest="mode", action="store_const", const="full", help="전체 검증")
    modes.add_argument(
        "--quick",
        dest="mode",
        action="store_const",
        const="quick",
        help="빌드·정적 검사·단위 테스트",
    )
    parser.add_argument("targets", nargs="*", help="tests/integration/... 파일 또는 node ID")
    args = parser.parse_args(argv)
    try:
        if args.mode == "focused":
            validate_targets(args.targets)
        elif args.targets:
            raise ValueError("전체·경량 검증에는 선택 대상을 지정하지 않습니다.")
        run = TestRun(args.mode, args.targets)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    result = 0
    try:
        run.execute()
    except (Exception, KeyboardInterrupt) as error:
        result = exit_code(error)
        print(
            f"검증 실패 또는 중단: exit={result}. 단계별 결과를 확인해 주세요.",
            file=sys.stderr,
        )
    finally:
        for sig in handlers:
            signal.signal(sig, signal.SIG_IGN)
        try:
            result = run.finish(result)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
