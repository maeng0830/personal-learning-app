import os
import stat
import subprocess
import sys
from pathlib import Path

from personal_learning_app.settings import BACKEND_DIR


def test_setup_creates_private_unique_secrets_and_never_overwrites(tmp_path: Path):
    command = [sys.executable, str(BACKEND_DIR.parent / "scripts/init-local-env.py"), "--test"]
    result = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True, check=True)
    destination = tmp_path / ".env.test"
    content = destination.read_text()
    values = dict(line.split("=", 1) for line in content.splitlines())
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert values["APP_ENV"] == "test"
    assert values["POSTGRES_DB"].startswith("pla_test_")
    assert values["APP_UID"] == str(os.getuid())
    assert len(values["APP_DB_PASSWORD"]) >= 40
    assert values["APP_DB_PASSWORD"] != values["POSTGRES_PASSWORD"]
    assert values["APP_DB_PASSWORD"] not in result.stdout + result.stderr
    assert values["POSTGRES_PASSWORD"] not in result.stdout + result.stderr
    export = tmp_path / values["KNOWLEDGE_EXPORT_HOST_DIR"]
    assert stat.S_IMODE(export.stat().st_mode) == 0o700
    second = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True)
    assert second.returncode != 0
    assert destination.read_text() == content
