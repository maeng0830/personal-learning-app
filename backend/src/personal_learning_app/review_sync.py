"""사용자가 시작한 Vault 작업과 JSON을 주고받는 앱 소유 로컬 명령입니다."""

import json
import os
import re
import sys

from personal_learning_app.corrections import export_requests, receive_result
from personal_learning_app.db import Database
from personal_learning_app.knowledge import MANIFEST_ID_PATTERN
from personal_learning_app.knowledge_imports import KnowledgeImportError
from personal_learning_app.settings import load_settings

USAGE = (
    "사용법: python -m personal_learning_app.review_sync {export SCOPE_KEY|receive RESULT_ID ...}"
)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    if not (
        (len(args) == 2 and args[0] == "export" and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", args[1]))
        or (len(args) >= 2 and args[0] == "receive")
    ):
        print(USAGE, file=sys.stderr)
        return 2
    if os.geteuid() == 0:
        print("일반 사용자로 실행해 주세요.", file=sys.stderr)
        return 1
    database = None
    try:
        settings = load_settings()
        database = Database(settings)
        if database.readiness_code() is not None:
            print("DB와 스키마를 확인해 주세요.", file=sys.stderr)
            return 1
        if args[0] == "export":
            print(json.dumps(export_requests(database.engine, args[1]), ensure_ascii=False))
            return 0
        failed = False
        for index, name in enumerate(args[1:], 1):
            try:
                if not re.fullmatch(MANIFEST_ID_PATTERN, name):
                    raise KnowledgeImportError("INVALID_INPUT")
                result = receive_result(database.engine, settings.knowledge_export_dir, name)
            except KnowledgeImportError as error:
                result = {"error": error.code}
            except Exception:
                result = {"error": "IMPORT_UNAVAILABLE"}
            failed |= "error" in result
            print(json.dumps({"index": index, **result}))
        return int(failed)
    except KnowledgeImportError as error:
        print(error.code, file=sys.stderr)
        return 1
    except Exception:
        print("정정 연동 실패. DB와 실행 환경을 확인해 주세요.", file=sys.stderr)
        return 1
    finally:
        if database is not None:
            database.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
