"""import 토큰을 로컬에서 발급·조회·폐기합니다. 비밀값은 출력하지 않습니다."""

import argparse
import json
import os
import sys
from pathlib import Path
from uuid import UUID

from personal_learning_app.db import Database
from personal_learning_app.import_auth import (
    ImportTokenError,
    issue_import_token,
    list_import_tokens,
    revoke_import_token,
)
from personal_learning_app.settings import load_settings

USAGE = (
    "python -m personal_learning_app.import_tokens "
    "{issue --scope KEY [--scope KEY] --output /private/token | list | revoke TOKEN_ID}"
)
ISSUE_FAILURE_HINT = (
    "발급 파일이 남아 있을 수 있습니다. 파일을 사용하지 말고 토큰 목록을 확인한 뒤 "
    "미사용 ID를 폐기하고 새 경로로 재발급해 주세요."
)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # 잘못 전달된 인자에 비밀값이 있어도 argparse가 원문을 출력하지 않게 합니다.
        raise ImportTokenError(USAGE)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    database = None
    issuing = False
    try:
        parser = _Parser(add_help=False, allow_abbrev=False)
        commands = parser.add_subparsers(dest="command", required=True)
        issue = commands.add_parser("issue", add_help=False, allow_abbrev=False)
        issue.add_argument("--scope", action="append", required=True)
        issue.add_argument("--output", required=True)
        commands.add_parser("list", add_help=False)
        revoke = commands.add_parser("revoke", add_help=False)
        revoke.add_argument("token_id")
        args = parser.parse_args(arguments)
        issuing = args.command == "issue"
        identifier = UUID(args.token_id) if args.command == "revoke" else None
        if os.geteuid() == 0:
            raise ImportTokenError("일반 사용자로 실행해 주세요.")
        database = Database(load_settings())
        if database.readiness_code() is not None:
            raise ImportTokenError(
                "DB·스키마를 준비한 뒤 실행해 주세요. alembic upgrade head가 필요합니다."
            )
        if args.command == "issue":
            identifier = issue_import_token(database.engine, args.scope, Path(args.output))
            print(f"토큰을 비공개 파일에 저장했습니다. token_id={identifier}")
        elif args.command == "list":
            print(json.dumps(list_import_tokens(database.engine), ensure_ascii=False))
        else:
            changed = revoke_import_token(database.engine, identifier)
            print("토큰을 폐기했습니다." if changed else "이미 폐기된 토큰입니다.")
        return 0
    except ImportTokenError as error:
        print(str(error), file=sys.stderr)
        return 1
    except ValueError:
        print(USAGE, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("작업을 취소했습니다.", file=sys.stderr)
        if issuing:
            print(ISSUE_FAILURE_HINT, file=sys.stderr)
        return 130
    except Exception:
        print("작업에 실패했습니다. 설정·DB·비공개 출력 폴더를 확인해 주세요.", file=sys.stderr)
        if issuing:
            print(ISSUE_FAILURE_HINT, file=sys.stderr)
        return 1
    finally:
        if database is not None:
            database.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
