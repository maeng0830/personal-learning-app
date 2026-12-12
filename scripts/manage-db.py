"""앱 DB 전체 백업과 새 Compose 프로젝트로의 격리 복원을 수행합니다."""

import argparse
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from time import gmtime, strftime
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
BACKUP_DIR = ROOT / ".local" / "backups"

# 비밀번호는 argv로 전달하지 않고 DB 컨테이너의 로컬 소켓을 사용합니다.
DUMP = 'exec pg_dump --no-password -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom'
RESTORE = (
    'exec pg_restore --no-password -U "$POSTGRES_USER" -d "$POSTGRES_DB" '
    '--role="$APP_DB_USER" --format=custom --single-transaction '
    "--clean --if-exists --no-owner --no-privileges"
)


def compose(env_file: Path, project: str) -> list[str]:
    return [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-f",
        str(ROOT / "compose.yaml"),
        "-p",
        project,
    ]


def run(command: list[str], *, stdin=None, stdout=subprocess.DEVNULL):
    # pg_restore 오류에는 개인 데이터·SQL이 포함될 수 있어 원문을 출력하지 않습니다.
    return subprocess.run(
        command, cwd=ROOT, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, check=True
    )


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("백업 디렉터리는 현재 사용자 소유의 0700 디렉터리여야 합니다.")


def backup(env_file: Path, project: str) -> Path:
    private_directory(BACKUP_DIR.parent)
    private_directory(BACKUP_DIR)
    timestamp = strftime("%Y%m%dT%H%M%SZ", gmtime())
    destination = BACKUP_DIR / f"{timestamp}-{uuid4().hex}.dump"
    descriptor, temporary_name = tempfile.mkstemp(prefix=".incomplete-", dir=BACKUP_DIR)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            run(compose(env_file, project) + ["exec", "-T", "db", "sh", "-ec", DUMP], stdout=stream)
            stream.flush()
            os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            if stream.read(5) != b"PGDMP":
                raise ValueError("custom format 백업을 생성하지 못했습니다.")
        # 같은 디렉터리에서 원자적으로 공개하며 기존 파일은 덮어쓰지 않습니다.
        os.link(temporary, destination)
        directory_fd = os.open(BACKUP_DIR, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return destination
    finally:
        temporary.unlink(missing_ok=True)


def restore(env_file: Path, archive: Path) -> str:
    # 기존 프로젝트 이름을 입력받지 않습니다. 매번 새 DB·볼륨만 생성합니다.
    project = "pla-restore-" + uuid4().hex
    command = compose(env_file, project)
    descriptor = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    # 헤더 검사 후 subprocess에 같은 FD를 넘기므로 read-ahead 버퍼를 사용하지 않습니다.
    with os.fdopen(descriptor, "rb", buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError("백업은 현재 사용자 소유의 0600 일반 파일이어야 합니다.")
        if stream.read(5) != b"PGDMP":
            raise ValueError("PostgreSQL custom format 백업만 복원할 수 있습니다.")
        stream.seek(0)
        volumes = run(["docker", "volume", "ls", "--format", "{{.Name}}"], stdout=subprocess.PIPE)
        containers = run(command + ["ps", "--all", "--quiet"], stdout=subprocess.PIPE)
        if (project + "_db-data").encode() in volumes.stdout.splitlines() or containers.stdout:
            raise ValueError("격리 프로젝트가 이미 존재하여 복원을 중단했습니다.")
        print(f"격리 프로젝트: {project}", flush=True)
        try:
            run(command + ["up", "-d", "--wait", "--wait-timeout", "60", "db"])
            run(command + ["exec", "-T", "db", "sh", "-ec", RESTORE], stdin=stream)
        except BaseException:
            # 중간 실패·취소에도 원본 DB는 건드리지 않고 격리 DB만 중지합니다.
            try:
                run(command + ["stop", "--timeout", "5", "db"])
            except (OSError, subprocess.SubprocessError):
                print("격리 DB 중지 실패: 위 프로젝트의 상태를 확인해 주세요.", file=sys.stderr)
            raise
    return project


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    backup_parser = subparsers.add_parser("backup", help=".local/backups에 전체 DB 백업")
    backup_parser.add_argument("--project", default="personal-learning-app")
    restore_parser = subparsers.add_parser("restore", help="새 격리 프로젝트의 DB에만 복원")
    restore_parser.add_argument("archive", type=Path)
    for subparser in (backup_parser, restore_parser):
        subparser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("root 대신 앱을 사용할 일반 WSL 사용자로 실행해 주세요.")
    try:
        env_file = args.env_file.absolute()
        if args.action == "backup":
            destination = backup(env_file, args.project)
            print(f"백업 완료: {destination}")
        else:
            project = restore(env_file, args.archive)
            command = compose(env_file, project)
            print("DB 복원 완료. 웹 앱은 시작하지 않았습니다.")
            print("일반 사용자 터미널에서 격리 DB의 복원 준비와 관리자 설정을 마치세요.")
            print(shlex.join(command + ["build", "app"]))
            print(
                shlex.join(
                    command + ["run", "--rm", "--no-deps", "app", "alembic", "upgrade", "head"]
                )
            )
            print(
                shlex.join(
                    command
                    + [
                        "run",
                        "--rm",
                        "--no-deps",
                        "app",
                        "python",
                        "-m",
                        "personal_learning_app.recovery",
                        "prepare-restore",
                    ]
                )
            )
            print(
                shlex.join(
                    command
                    + [
                        "run",
                        "--rm",
                        "--no-deps",
                        "app",
                        "python",
                        "-m",
                        "personal_learning_app.admin",
                        "reset-password",
                    ]
                )
            )
            print("관리자가 없는 백업이면 reset-password 대신 init을 실행해 주세요.")
            print("복원 준비·재설정 실패 시 앱을 시작하지 말고 원인을 해결한 뒤 다시 실행하세요.")
            recovery_command = command + [
                "run",
                "--rm",
                "--no-deps",
                "app",
                "python",
                "-m",
                "personal_learning_app.recovery",
            ]
            resume_preview = shlex.join(recovery_command + ["resume-jobs", "--dry-run"])
            cost_preview = shlex.join(recovery_command + ["reconcile-costs", "--dry-run"])
            print("복원 점검만 할 때는 아래 두 조회에서 멈추세요.")
            print(resume_preview)
            print(cost_preview)
            print("실제 복구에서만 필요한 import 토큰을 새 파일로 재발급하세요.")
            print("필요한 scope에 최신 상태의 새 revision FULL을 반영하고 재개 계획을 확인하세요.")
            print(resume_preview)
            print(shlex.join(recovery_command + ["resume-jobs"]))
            print("작업 재개 후에도 비용 확인 전에는 새 유료 예약이 차단됩니다.")
            print(cost_preview)
            print("전용 증빙을 확인한 경우에만 비용을 승인하세요.")
            print(shlex.join(recovery_command + ["reconcile-costs"]))
            print("격리 DB를 운영에 합치지 않습니다.")
            print("아래 명령은 격리 DB를 삭제합니다. 복구에 사용할 DB에서는 실행하지 마세요.")
            print(shlex.join(command + ["down", "--volumes", "--remove-orphans"]))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            "작업 실패: 설정 파일·Docker/DB 상태·파일 형식/권한·디스크 공간을 확인해 주세요. "
            "불완전한 백업을 완료 파일로 게시하지 않으며 기존 백업과 원본 DB는 보존합니다.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("작업을 취소했습니다.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
