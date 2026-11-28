"""WSL 로컬 실행·격리 테스트에 필요한 비밀 설정을 새 파일로 생성합니다."""

import argparse
import os
import secrets
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", help="격리 테스트용 .env.test 생성")
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("root 대신 앱을 사용할 일반 WSL 사용자로 실행해 주세요.")
    destination = Path(".env.test" if args.test else ".env")
    if destination.exists():
        parser.error(f"{destination} 파일이 이미 있어 변경하지 않았습니다.")
    private_dir = Path(".local")
    export_dir = private_dir / ("test-knowledge-export" if args.test else "knowledge-export")
    private_dir.mkdir(mode=0o700, exist_ok=True)
    export_dir.mkdir(mode=0o700, exist_ok=True)
    values = {
        "COMPOSE_PROJECT_NAME": "personal-learning-app-test"
        if args.test
        else "personal-learning-app",
        "APP_ENV": "test" if args.test else "production",
        "APP_ORIGIN": "http://localhost:18081" if args.test else "http://localhost:18080",
        "APP_UID": str(os.getuid()),
        "APP_GID": str(os.getgid()),
        "POSTGRES_DB": "pla_test_runtime" if args.test else "personal_learning",
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "APP_DB_USER": "personal_learning",
        "APP_DB_PASSWORD": secrets.token_urlsafe(32),
        "KNOWLEDGE_EXPORT_HOST_DIR": f"./{export_dir}",
    }
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write("".join(f"{key}={value}\n" for key, value in values.items()))
    print(f"{destination} 생성 완료. 비밀값은 출력하지 않습니다.")


if __name__ == "__main__":
    main()
