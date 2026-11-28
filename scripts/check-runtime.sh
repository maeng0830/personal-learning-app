#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

if [[ ! -f .env.test ]]; then
  python3 scripts/init-local-env.py --test
fi

# 실행마다 새 프로젝트를 사용하여 기존 개발·운영 컨테이너와 볼륨을 보존합니다.
export COMPOSE_PROJECT_NAME="pla-test-runtime-${BASHPID}"
dc() {
  docker compose --env-file .env.test -f compose.yaml -f compose.test.yaml "$@"
}

dc config --format json | python3 -c '
import json, pathlib, sys
config = json.load(sys.stdin)
app = config["services"]["app"]
assert app["environment"]["APP_ENV"] == "test", "APP_ENV must be test"
assert app["environment"]["POSTGRES_DB"].startswith("pla_test_"), "Test DB prefix required"
assert not config["services"]["db"].get("ports"), "DB port must not be published"
assert app["ports"][0]["host_ip"] == "127.0.0.1", "Loopback binding required"
assert "POSTGRES_PASSWORD" not in app["environment"], "Admin DB secret must not reach app"
export = next(v for v in app["volumes"] if v["target"] == "/data/knowledge-export")
assert export["read_only"], "Read-only export mount required"
assert pathlib.Path(export["source"]).resolve() == pathlib.Path(".local/test-knowledge-export").resolve(), "Isolated test export required"
'

cleanup() {
  local pla_result=$?
  trap - EXIT
  dc down --volumes --remove-orphans || pla_result=1
  exit "$pla_result"
}
trap cleanup EXIT

dc build app
dc run --rm --no-deps app python -m ruff check --config pyproject.toml src tests migrations
dc run --rm --no-deps app python -m ruff format --check src tests migrations
# 호스트 운영 도구는 WSL 기본 Python 3.10 문법을 유지합니다.
dc run --rm --no-deps app python -m ruff check --config pyproject.toml --target-version py310 /app/scripts
dc run --rm --no-deps app python -m ruff format --check --config pyproject.toml --target-version py310 /app/scripts
dc run --rm --no-deps app python -m pytest -q -m 'not integration'
dc up -d --wait --wait-timeout 60 db
dc run --rm --no-deps app python -m pytest -q -m integration
dc run --rm --no-deps app alembic upgrade head
dc up -d --wait --wait-timeout 60 app

check_http() {
  python3 - "$1" "$2" <<'PY'
import sys
import time
import urllib.error
import urllib.request

expected, path = int(sys.argv[1]), sys.argv[2]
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
        print(f"PASS: {path} -> {actual}")
        break
    time.sleep(0.25)
else:
    raise SystemExit(f"Unexpected status for {path}: {actual}; expected {expected}")
PY
}

check_http 200 /
check_http 200 /health/live
check_http 200 /health/ready
check_http 404 /api/v1/not-implemented
check_http 404 /assets/missing.js

dc exec -T app python - <<'PY'
import errno
import os
from pathlib import Path
from uuid import uuid4

assert os.geteuid() != 0, "Application must not run as root"
assert "POSTGRES_PASSWORD" not in os.environ
target = Path("/data/knowledge-export") / ("write-probe-" + uuid4().hex)
try:
    with target.open("x"):
        pass
except OSError as error:
    assert error.errno == errno.EROFS, "Export mount must be read-only"
else:
    target.unlink()
    raise AssertionError("Export mount was writable")
print("PASS: non-root app and read-only export")
PY

pla_app_before="$(dc ps -q app)"
dc stop --timeout 5 db
check_http 503 /health/ready
check_http 200 /health/live
dc up -d --wait --wait-timeout 60 db
check_http 200 /health/ready
[[ "$(dc ps -q app)" == "$pla_app_before" ]]
printf '%s\n' 'PASS: DB recovery without restarting the app.'
python3 scripts/check-database-recovery.py --project "$COMPOSE_PROJECT_NAME"
printf '%s\n' 'PASS: all runtime checks completed.'
