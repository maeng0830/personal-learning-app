"""격리 테스트 프로젝트에서 실제 DB 백업·복원과 재생성 후 영속화를 검증합니다."""

import argparse
import contextlib
import http.cookiejar
import importlib.util
import io
import json
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("manage_db", ROOT / "scripts/manage-db.py")
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)

PASSWORD = "recovery-test-original-password"

# 이 검증은 운영에 없는 가짜 업무 테이블을 넣어 인증 테이블 외의 전체 복원도 확인합니다.
SEED = """
from sqlalchemy import text
from personal_learning_app.auth import initialize_admin
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
initialize_admin(database.engine, "recovery-test-original-password")
with database.engine.begin() as connection:
    connection.execute(text(
        "CREATE TABLE recovery_sentinel (id bigserial PRIMARY KEY, value jsonb, content bytea)"
    ))
    connection.execute(
        text("INSERT INTO recovery_sentinel(value, content) "
             "VALUES (CAST(:value AS jsonb), :content)"),
        {"value": '{"note":"복원 확인"}', "content": bytes.fromhex("00ffab")},
    )
database.engine.dispose()
"""

VERIFY = """
from sqlalchemy import text
from personal_learning_app.auth import PASSWORD_HASH, session_status
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
database = Database(settings)
assert database.readiness_code() is None
with database.engine.connect() as connection:
    row = connection.execute(text("SELECT value, content FROM recovery_sentinel WHERE id=1")).one()
    assert row.value == {"note": "복원 확인"} and row.content == bytes.fromhex("00ffab")
    assert connection.execute(text(
        "SELECT last_value FROM recovery_sentinel_id_seq"
    )).scalar_one() == 1
    assert connection.execute(text("SELECT attempt_count FROM auth_login_limits")).scalar_one() == 5
    credential = connection.execute(text(
        "SELECT password_hash, credential_version FROM admin_credentials"
    )).one()
    assert credential.credential_version == 1
    assert PASSWORD_HASH.verify("recovery-test-original-password", credential.password_hash)
assert session_status(database.engine, TOKEN) == EXPECTED_SESSION
database.engine.dispose()
"""

RESET = """
import runpy
from sqlalchemy import text
from personal_learning_app.auth import PASSWORD_HASH, session_status
from personal_learning_app.settings import Settings
from personal_learning_app.db import Database
settings = Settings()
assert settings.app_env == "test" and settings.postgres_db.startswith("pla_test_")
helpers = runpy.run_path("tests/integration/test_admin_cli.py")
replacement = "recovery-test-replacement-password"
status, transcript = helpers["run_terminal"](
    ["reset-password"],
    [("RESET을 입력하세요: ", "RESET")] + helpers["password_answers"](replacement),
)
assert status == 0 and "모든 세션을 무효화" in transcript
assert replacement not in transcript
database = Database(settings)
with database.engine.connect() as connection:
    assert connection.execute(text("SELECT count(*) FROM admin_sessions")).scalar_one() == 0
    credential = connection.execute(text(
        "SELECT password_hash, credential_version FROM admin_credentials"
    )).one()
    assert credential.credential_version == 2
    assert PASSWORD_HASH.verify(replacement, credential.password_hash)
    assert connection.execute(text("SELECT attempt_count FROM auth_login_limits")).scalar_one() == 5
    value = connection.execute(text("SELECT value FROM recovery_sentinel WHERE id=1")).scalar_one()
    assert value == {"note": "복원 확인"}
assert not session_status(database.engine, TOKEN)["authenticated"]
database.engine.dispose()
"""


def python_probe(command: list[str], source: str, *, running: bool) -> None:
    arguments = ["exec", "-T", "app"] if running else ["run", "--rm", "--no-deps", "-T", "app"]
    with tempfile.TemporaryFile() as stream:
        stream.write(source.encode())
        stream.seek(0)
        recovery.run(command + arguments + ["python", "-"], stdin=stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    if not args.project.startswith("pla-test-runtime-"):
        parser.error("check-runtime.sh가 만든 격리 프로젝트만 검증할 수 있습니다.")
    env_file = ROOT / ".env.test"
    command = recovery.compose(env_file, args.project) + ["-f", str(ROOT / "compose.test.yaml")]
    config = json.loads(
        recovery.run(command + ["config", "--format", "json"], stdout=subprocess.PIPE).stdout
    )
    app = config["services"]["app"]
    assert app["environment"]["APP_ENV"] == "test"
    assert app["environment"]["POSTGRES_DB"].startswith("pla_test_")
    assert not config["services"]["db"].get("ports")
    assert app["ports"][0]["host_ip"] == "127.0.0.1"
    origin = app["environment"]["APP_ORIGIN"]
    assert origin == "http://localhost:18081"
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
    )

    def request(path, body=None):
        headers = {"Origin": origin, "Content-Type": "application/json"}
        data = None if body is None else json.dumps(body).encode()
        try:
            with opener.open(
                urllib.request.Request(origin + path, data=data, headers=headers), timeout=10
            ) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    restored = []
    archive = None

    def isolated_restore(path):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            try:
                return recovery.restore(env_file, path)
            finally:
                if output.getvalue():
                    project = output.getvalue().splitlines()[0].split()[-1]
                    assert project.startswith("pla-restore-")
                    restored.append(project)

    try:
        python_probe(command, SEED, running=True)
        status, session = request("/api/v1/auth/login", {"password": PASSWORD})
        assert status == 200 and session["authenticated"]
        jar = next(
            handler.cookiejar
            for handler in opener.handlers
            if isinstance(handler, urllib.request.HTTPCookieProcessor)
        )
        token = next(cookie.value for cookie in jar if cookie.name == "pla_session")
        for _ in range(4):
            assert request("/api/v1/auth/login", {"password": "incorrect-test-password"})[0] == 401
        assert request("/api/v1/auth/login", {"password": PASSWORD})[0] == 429
        prefix = "TOKEN = " + repr(token) + "\nEXPECTED_SESSION = " + repr(session) + "\n"
        original_ids = recovery.run(command + ["ps", "--quiet"], stdout=subprocess.PIPE).stdout
        recovery.run(
            command
            + ["up", "-d", "--force-recreate", "--wait", "--wait-timeout", "60", "db", "app"]
        )
        assert (
            recovery.run(command + ["ps", "--quiet"], stdout=subprocess.PIPE).stdout != original_ids
        )
        assert request("/api/v1/auth/session") == (200, session)
        assert request("/api/v1/auth/login", {"password": PASSWORD})[0] == 429
        python_probe(command, prefix + VERIFY, running=True)
        print(
            "PASS: container recreation preserves data, session expiry and login limit", flush=True
        )

        archive = recovery.backup(env_file, args.project)
        project = isolated_restore(archive)
        target = recovery.compose(env_file, project) + ["-f", str(ROOT / "compose.test.yaml")]
        assert not recovery.run(target + ["ps", "--quiet", "app"], stdout=subprocess.PIPE).stdout
        recovery.run(target + ["build", "app"])
        recovery.run(target + ["run", "--rm", "--no-deps", "app", "alembic", "upgrade", "head"])
        python_probe(target, prefix + VERIFY, running=False)
        python_probe(target, prefix + RESET, running=False)
        assert request("/api/v1/auth/session") == (200, session)
        python_probe(command, prefix + VERIFY, running=True)
        print(
            "PASS: whole DB restored in isolation; real TTY reset revokes restored sessions only",
            flush=True,
        )

        # 헤더는 맞지만 중간이 잘린 백업도 복원 성공으로 처리하지 않습니다.
        with tempfile.NamedTemporaryFile(
            dir=recovery.BACKUP_DIR, prefix=".corrupt-test-"
        ) as corrupt:
            content = archive.read_bytes()
            corrupt.write(content[:-32])
            corrupt.flush()
            try:
                isolated_restore(Path(corrupt.name))
            except subprocess.CalledProcessError:
                failed_project = restored[-1]
            else:
                raise AssertionError("Truncated archive must not restore successfully")
            failed = recovery.compose(env_file, failed_project)
            assert not recovery.run(failed + ["ps", "--quiet"], stdout=subprocess.PIPE).stdout
            recovery.run(failed + ["up", "-d", "--wait", "--wait-timeout", "60", "db"])
            with tempfile.TemporaryFile() as sql:
                sql.write(
                    b"SELECT count(*) FROM information_schema.tables WHERE table_schema='public';\n"
                )
                sql.seek(0)
                result = recovery.run(
                    failed
                    + [
                        "exec",
                        "-T",
                        "db",
                        "sh",
                        "-ec",
                        'exec psql -X --no-password -U "$APP_DB_USER" -d "$POSTGRES_DB" '
                        "-v ON_ERROR_STOP=1 -At",
                    ],
                    stdin=sql,
                    stdout=subprocess.PIPE,
                )
            assert result.stdout.strip() == b"0", "Failed restore must roll back all tables"
        assert request("/api/v1/auth/session") == (200, session)
        print("PASS: truncated restore rolls back; source DB remains accessible", flush=True)
    finally:
        try:
            errors = []
            for project in restored:
                try:
                    recovery.run(
                        recovery.compose(env_file, project)
                        + ["down", "--volumes", "--remove-orphans"]
                    )
                except (OSError, subprocess.SubprocessError) as error:
                    errors.append(error)
            if errors:
                raise RuntimeError("격리 복원 테스트 리소스 정리에 실패했습니다.") from errors[0]
        finally:
            if archive is not None:
                archive.unlink()


if __name__ == "__main__":
    main()
