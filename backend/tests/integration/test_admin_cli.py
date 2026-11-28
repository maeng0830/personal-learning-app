import errno
import os
import pty
import select
import subprocess
import sys
from time import monotonic

import pytest
from sqlalchemy import text

from personal_learning_app.auth import PASSWORD_HASH

pytestmark = pytest.mark.integration
COMMAND = [sys.executable, "-m", "personal_learning_app.admin"]
PASSWORD = "test-only-hidden-password"
REPLACEMENT = "test-only-new-hidden-password"


def run_terminal(arguments, answers):
    master, slave = pty.openpty()
    process = subprocess.Popen(COMMAND + arguments, stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    transcript = bytearray()
    pending = list(answers)
    deadline = monotonic() + 15
    try:
        while monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                transcript.extend(chunk)
                if pending and pending[0][0].encode() in transcript:
                    _, answer = pending.pop(0)
                    os.write(master, (answer + "\n").encode())
            elif process.poll() is not None:
                break
        else:
            pytest.fail("Administrator CLI did not finish within the timeout")
        assert not pending, "Administrator CLI did not request the expected input"
        return process.wait(timeout=3), transcript.decode()
    finally:
        os.close(master)
        if process.poll() is None:
            process.kill()
            process.wait()


def password_answers(password):
    return [("새 비밀번호: ", password), ("새 비밀번호 확인: ", password)]


def test_real_tty_init_reset_and_hidden_input(migrated_engine):
    status, transcript = run_terminal(["init"], password_answers(PASSWORD))
    assert status == 0 and "초기 설정했습니다" in transcript
    assert PASSWORD not in transcript
    with migrated_engine.connect() as connection:
        encoded = connection.execute(
            text("SELECT password_hash FROM admin_credentials")
        ).scalar_one()
        assert PASSWORD_HASH.verify(PASSWORD, encoded)
    status, transcript = run_terminal(
        ["reset-password"],
        [("RESET을 입력하세요: ", "RESET")] + password_answers(REPLACEMENT),
    )
    assert status == 0 and "모든 세션을 무효화" in transcript
    assert REPLACEMENT not in transcript
    with migrated_engine.connect() as connection:
        row = connection.execute(
            text("SELECT password_hash, credential_version FROM admin_credentials")
        ).one()
        assert PASSWORD_HASH.verify(REPLACEMENT, row.password_hash)
        assert row.credential_version == 2


def test_cli_rejects_piped_password_without_modifying_database(migrated_engine):
    result = subprocess.run(
        COMMAND + ["init"],
        input=PASSWORD + "\n",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert PASSWORD not in result.stdout + result.stderr
    with migrated_engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM admin_credentials")).scalar_one() == 0


def test_cli_missing_schema_fails_before_password_prompt(database_engine):
    status, transcript = run_terminal(["init"], [])
    assert status == 1 and "alembic upgrade head" in transcript
    assert "새 비밀번호:" not in transcript
