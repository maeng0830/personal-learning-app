import getpass
import os
import sys
import warnings

from personal_learning_app.auth import (
    AdminError,
    PasswordValidationError,
    initialize_admin,
    reset_password,
    validate_password,
)
from personal_learning_app.db import Database
from personal_learning_app.settings import load_settings

USAGE = "사용법: python -m personal_learning_app.admin {init|reset-password}"


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments in (["--help"], ["-h"]):
        print(USAGE)
        return 0
    if len(arguments) != 1 or arguments[0] not in {"init", "reset-password"}:
        print(USAGE, file=sys.stderr)
        return 2
    if os.geteuid() == 0 or not sys.stdin.isatty() or not sys.stderr.isatty():
        print("일반 사용자의 대화형 TTY에서 실행해 주세요.", file=sys.stderr)
        return 1

    database = None
    try:
        database = Database(load_settings())
        if database.readiness_code() is not None:
            print(
                "DB와 스키마를 준비한 뒤 실행해 주세요. alembic upgrade head가 필요합니다.",
                file=sys.stderr,
            )
            return 1
        if arguments[0] == "reset-password":
            if input("모든 세션을 무효화하고 재설정하려면 RESET을 입력하세요: ") != "RESET":
                print("재설정을 취소했습니다.")
                return 1
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("새 비밀번호: ", stream=sys.stderr)
            validate_password(password)
            confirmation = getpass.getpass("새 비밀번호 확인: ", stream=sys.stderr)
        if password != confirmation:
            print("비밀번호가 일치하지 않습니다.", file=sys.stderr)
            return 1
        if arguments[0] == "init":
            initialize_admin(database.engine, password)
            print("관리자 비밀번호를 초기 설정했습니다.")
        else:
            reset_password(database.engine, password)
            print("관리자 비밀번호를 재설정하고 모든 세션을 무효화했습니다.")
        return 0
    except (AdminError, PasswordValidationError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n작업을 취소했습니다.", file=sys.stderr)
        return 130
    except EOFError, getpass.GetPassWarning:
        print(
            "숨김 입력을 완료하지 못했습니다. 대화형 TTY에서 다시 실행해 주세요.", file=sys.stderr
        )
        return 1
    except Exception:
        # DB·해시 예외 원문에는 설정과 비밀값이 포함될 수 있습니다.
        print("작업에 실패했습니다. 설정·DB 상태를 확인해 주세요.", file=sys.stderr)
        return 1
    finally:
        if database is not None:
            database.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
