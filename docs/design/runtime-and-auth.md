# 실행 기반과 관리자 인증 상세 설계

이 문서는 `personal-learning-app`의 실행 환경과 단일 관리자 인증을 구현하기 위한 계약입니다. [아키텍처](../architecture.md)의 책임·보안·운영 정책을 유지하면서 프로젝트 배치, 설정, 컨테이너 시작, DB 변경, 인증 API와 실패 시 동작을 구체화합니다. 구현 순서와 단계 전체의 완료 기준은 [구현 계획](../implementation-plan.md)을 따릅니다.

전체 흐름은 **설정 검사 → PostgreSQL 준비 → 명시적 migration → 앱 실행 → 로컬 관리자 초기 설정 → 브라우저 로그인 → 인증된 API 사용**입니다. DB나 브라우저가 재시작되어도 유효한 세션은 유지하며, 비밀번호 재설정과 로그아웃은 DB에서 세션 효력을 없앱니다.

**작성일: 2026-11-28. 갱신일: 2026-11-29. 상태: 실행 기반·관리자 인증·DB 백업/격리 복원 구현입니다.** 관리자 자격·세션·시도 제한 스키마, 로그인/로그아웃 API·화면과 CSRF/Origin 보호를 제공합니다. 실제 사용 명령과 확인 범위는 [운영 문서](../operations.md)를 따릅니다. Windows 브라우저·WSL 재시작 후 앱 복구와 사용자 수동 검증에 의한 터미널 종료 후 접속 유지·Windows 재부팅 후 자동 시작 확인을 포함해 2단계를 완료했습니다.

## 1. 구현 범위와 선택 이유

| 항목 | 설계 | 이유와 비용 |
|---|---|---|
| 배포 | Compose의 지속 실행 서비스는 `app`, `db` | 기존 운영 정책을 따릅니다. React 빌드에만 Node를 사용하고 운영 프론트엔드 서버는 추가하지 않습니다. |
| Python 환경 | 호스트 시스템 Python과 분리한 Python 3.14 컨테이너 | WSL 시스템 패키지를 바꾸지 않습니다. 로컬 개발용 가상환경도 같은 Python 계열을 사용해야 합니다. |
| DB 접근 | SQLAlchemy 동기 `Session`과 Psycopg 3 | 단일 관리자 앱의 짧은 DB 작업부터 단순하게 구현합니다. DB 작업은 FastAPI의 동기 경로에서 처리하며 이벤트 루프에서 직접 실행하지 않습니다. |
| 스키마 변경 | 배포 시 별도 Alembic 명령 | 자동 재시작이 스키마를 바꾸지 않습니다. 업데이트 때 백업·migration 명령을 실행해야 합니다. |
| 인증 | 불투명 세션 쿠키와 PostgreSQL 세션 | 기존 7일 세션·즉시 무효화 정책에 맞습니다. JWT·OAuth·외부 인증 서비스는 도입하지 않습니다. |
| 설정 | `pydantic-settings`로 프로세스 환경 읽기 | 인프라 설정과 비밀값은 재시작 시 적용합니다. LLM의 목적별 선택은 DB에서 관리합니다. |

향후 비동기 LLM 호출과 작업 실행기는 별도 상세 설계에서 다룹니다. 외부 호출 중 DB 트랜잭션을 유지하거나 요청의 `Session`을 작업 실행기에 넘기지 않습니다. 동기·비동기 ORM을 동시에 준비하거나 미래 모듈용 빈 인터페이스·디렉터리를 만들지 않습니다.

## 2. 버전과 의존성 재현

### 실행 환경

2026-11-28에 공식 배포 정보를 조회하여 다음 시작 버전을 선택했습니다. 최신 버전이라는 이유로 계열을 자동 변경하지 않습니다.

| 구성 | 시작 버전 | 반영 위치 |
|---|---|---|
| Python | `3.14.10` | Python 빌드·실행 이미지와 CI |
| Node.js | `24.22.3` | React 빌드 이미지, 로컬 개발 버전, CI |
| PostgreSQL | `18.7` | `db` 이미지와 통합 테스트 |
| FastAPI / Uvicorn | `0.165.0` / `0.54.0` | Python 의존성 |
| SQLAlchemy / Alembic | `2.1.9` / `1.20.1` | Python 의존성 |
| Psycopg | `psycopg[binary]==3.3.9` | Python 의존성 |
| Pydantic / pydantic-settings | `2.14.4` / `2.16.3` | Python 의존성 |
| 비밀번호 해시 | `pwdlib[argon2]==0.4.2` | 로컬 관리자 CLI와 비밀번호 검증 |
| React / React DOM | 각각 `19.3.1` | npm 의존성 |
| TypeScript / Vite | `6.0.3` / `8.4.0` | npm 개발 의존성 |
| Vite React 플러그인 | `@vitejs/plugin-react==6.3.0` | npm 개발 의존성 |
| Python 잠금 생성 도구 | `pip-tools==7.7.0` | 개발·잠금 생성 환경만 사용 |

Python은 최신 기능 계열을 바로 도입하기보다 3.14 계열로 시작합니다. Node 24는 지원 중인 LTS 계열이며, Vite의 Node 요구 조건도 만족합니다. PostgreSQL 18은 지원 중인 계열로 시작하고 메이저 변경은 별도 데이터 이전 작업으로 다룹니다. 근거는 [Python 릴리스](https://www.python.org/downloads/release/python-31410/), [Node 다운로드](https://nodejs.org/en/download/), [Node 지원 일정](https://github.com/nodejs/Release), [PostgreSQL 지원 정책](https://www.postgresql.org/support/versioning/), [Vite 실행 조건](https://vite.dev/guide/)입니다.

라이브러리의 시작 버전은 공식 PyPI·npm 메타데이터에서 확인한 값입니다. **버전 공개 여부와 요구 조건 확인은 조합 전체의 호환성 검증을 의미하지 않습니다.** 첫 구현에서 해당 Python·Node 환경으로 설치·테스트·빌드를 수행합니다. 충돌이 있으면 실패한 패키지와 지원 조건을 기록하고 필요한 버전만 조정합니다. 임의의 최신 버전으로 전체를 올리지 않습니다.

첫 기반 구현에서는 `typescript-eslint@8.74.0`의 지원 범위가 `typescript >=4.8.4 <6.1.0`이어서 TypeScript를 7.0.2에서 6.0.3으로 조정했습니다. [공식 패키지 메타데이터](https://registry.npmjs.org/typescript-eslint/8.74.0)를 근거로 하며 Node 24에서 타입·린트·빌드를 확인했습니다. Starlette 1.10의 테스트 클라이언트는 HTTPX2를 권장하므로 개발 의존성은 `httpx2==2.16.2`를 사용합니다. [Starlette TestClient 안내](https://starlette.dev/testclient/)

Python 직접 의존성은 `backend/pyproject.toml`에 선언하고, 같은 Python 환경에서 `pip-compile --generate-hashes`로 운영·개발용 requirements 잠금 파일을 생성합니다. 설치는 해시 검증을 사용하고 개발 잠금도 운영 버전과 맞춥니다. 프론트엔드는 npm과 `package-lock.json`, 설치 명령 `npm ci`를 사용합니다. 잠금 파일은 Git에서 관리하고 컨테이너 빌드·CI 중 재생성하지 않습니다. `pip-tools`는 앱 실행 의존성에 넣지 않습니다.

이미지는 Docker Official Images의 Debian 계열을 사용합니다. 첫 구현에서 정확한 패치·배포판 태그의 존재와 빌드를 확인하고 `태그@sha256:digest`를 Dockerfile·Compose에 기록합니다. 이 문서에는 조회하지 않은 이미지 digest를 만들지 않습니다. `latest` 태그나 메이저 태그만으로 운영 이미지를 고정하지 않으며, 보안 패치 갱신은 검증 후 별도 변경으로 기록합니다. 테스트·린트 도구와 간접 의존성의 정확한 버전도 최초 잠금 생성 시 기록합니다.

현재 Python `3.14.10-slim-bookworm`·Node `24.22.3-bookworm-slim`은 [Dockerfile](../../Dockerfile), PostgreSQL `18.7-bookworm`은 [Compose](../../compose.yaml)에 확인한 digest로 고정했습니다. 운영·개발 requirements와 npm 잠금으로 설치·빌드를 확인했습니다. pwdlib의 Argon2id 비용 측정은 운영 문서에 기록하며 브라우저 검증 범위와 남은 운영 검증도 같은 문서에 구분합니다.

## 3. 프로젝트 배치와 UI/API 경계

실행 기반·로컬 관리자 관리·브라우저 인증에 필요한 현재 파일 구조입니다.

```text
backend/
  pyproject.toml
  requirements.txt
  requirements-dev.txt
  src/personal_learning_app/
    main.py
    settings.py
    db.py
    api/
      health.py
      auth.py                 # 인증 상태·로그인·로그아웃 API
    auth.py                   # 인증 모델·비밀번호·세션·시도 제한·로컬 관리
    admin.py                  # 로컬 초기 설정·재설정 진입점
  migrations/
  tests/
frontend/
  package.json
  package-lock.json
  src/
Dockerfile
compose.yaml
docker/postgres/init-app-db.sh
.env.example
.github/workflows/ci.yml
```

`create_app()`에서 설정·DB·정적 경로를 조립하고, 프로세스 import 자체에서 DB 연결이나 관리자 초기화를 실행하지 않습니다. FastAPI lifespan에서 연결 풀과 생성·replay 실행기의 수명을 관리합니다. 종료 시 새 작업 진입을 멈추고 진행 중 작업을 마친 뒤 연결 풀을 정리합니다. 현재 무료 replay·만료 정리를 자동 처리하고, 생성 호출은 개발/테스트의 명시적 대역 허가만 사용합니다. [실행기 계약](quiz-and-learning.md#320-생성replay-영속-실행기와-앱-수명주기의-구현-계약)을 따릅니다. 프로세스당 Uvicorn worker는 우선 1개로 운영하며 DB 제약과 트랜잭션으로 동시 요청의 무결성을 보장합니다.

운영 이미지는 Node 단계에서 React를 빌드하고 Python 실행 단계에 정적 결과와 백엔드만 복사합니다. 앱 프로세스는 root가 아닌 사용자로 실행합니다. 정적 UI·API는 `http://localhost:18080` 한 Origin을 사용합니다. 개발은 Vite `http://localhost:5173`과 FastAPI `127.0.0.1:8000`으로 실행하며, 브라우저의 `/api`, `/health/live`, `/health/ready` 요청을 Vite가 FastAPI로 proxy합니다. 개발 Origin은 `http://localhost:5173`으로 설정합니다.

API와 health 라우트를 먼저 등록하고 `/assets/`는 정적 파일로 제공합니다. SPA 문서는 `/`, `/login`처럼 등록한 화면 경로의 GET에만 제공합니다. 존재하지 않는 `/api/...`, `/health/...`, asset 경로와 잘못된 HTTP 메서드를 HTML 200으로 바꾸지 않습니다. 운영에서는 개발용 `/docs`, `/redoc`, `/openapi.json`을 비활성화합니다. 정적 파일에는 개인 데이터·비밀값을 넣지 않으며 실제 데이터 접근은 항상 API 인증으로 제한합니다.

## 4. 설정 계약

앱 설정은 기본값과 프로세스 환경으로 구성하고, 필수값 누락·잘못된 타입·허용하지 않은 Origin은 프로세스 시작 시 오류로 종료합니다. 설정 오류 메시지에는 필드 이름과 사유만 남기고 입력값·접속 문자열은 출력하지 않습니다.

Compose 루트 `.env`는 Compose가 읽어 필요한 변수만 각 서비스에 전달합니다. 앱이 작업 디렉터리의 `.env`를 암묵적으로 찾아 읽지 않습니다. 호스트 개발도 명시적으로 환경을 주입하고, DB·인증 테스트는 테스트 전용 설정을 전달합니다. 프론트엔드의 `VITE_*`에는 비밀값을 전달하지 않습니다.

| 설정 | 기본값·형식 | 검증·적용 |
|---|---|---|
| `APP_ENV` | `production`, `development`, `test` 중 하나, 기본 `production` | 개발 기능·오류 노출 범위 구분 |
| `APP_ORIGIN` | 기본 `http://localhost:18080` | 경로·사용자 정보·query 없는 단일 Origin. 현재 `localhost`·`127.0.0.1`만 허용. 호스트 대소문자·기본 포트·끝 `/`는 브라우저 Origin 형식으로 정규화 |
| `POSTGRES_DB` | `personal_learning` | 앱 전용 DB 이름. app·db에 동일 값 전달 |
| `POSTGRES_USER` | `postgres` | DB 컨테이너 초기화·로컬 DB 관리에만 사용. app에 전달하지 않음 |
| `POSTGRES_PASSWORD` | 필수 비밀값, 기본값 없음 | DB 초기 관리 role의 비밀번호. db에만 전달 |
| `APP_DB_USER` | `personal_learning` | 앱과 migration의 전용 접속 role. app과 DB 최초 초기화에 전달 |
| `APP_DB_PASSWORD` | 필수 비밀값, 기본값 없음 | 앱 전용 role의 비밀번호. 빈 값·예제값·개행·NUL 금지 |
| `OPENAI_API_KEY` | 선택 비밀값, 기본 빈 값 | app에만 전달하고 테스트용 Compose에서는 비웁니다. 비어 있거나 공백·비ASCII·제어 문자가 있으면 목적별 설정 저장을 차단하며 앱 기동과 조회는 유지합니다. |
| `DB_HOST` / `DB_PORT` | Compose에서 `db` / `5432` | 개발 API도 컨테이너에서 같은 서비스 이름으로 연결. DB 호스트 포트 공개 없음 |
| `APP_UID` / `APP_GID` | Compose용 호스트 사용자 UID/GID | 설치 시 `id -u`, `id -g`로 확인한 값을 사용. app은 UID 0으로 실행 금지 |
| `KNOWLEDGE_EXPORT_HOST_DIR` | Compose용 호스트 폴더 | 앱에 경로 원문 전달 불필요. 처음에는 비어 있는 로컬 폴더 사용 |
| `KNOWLEDGE_EXPORT_DIR` | 컨테이너 내부 `/data/knowledge-export` | 존재하는 디렉터리인지 검사. 읽기 전용 mount. 빈 폴더 허용 |

앱은 개별 DB 설정으로 SQLAlchemy `URL.create()`를 사용하여 접속 URL을 만듭니다. 비밀번호에 URL 예약 문자가 있어도 문자열 결합으로 손상되지 않게 합니다. DB 연결 풀은 `pool_pre_ping=True`, 크기 5·추가 연결 0·대기 5초로 시작하고, 연결 시도와 readiness 쿼리에도 각각 최대 3초의 제한을 둡니다. 실패를 무한 재시도하는 HTTP 요청은 만들지 않습니다.

DB 최초 초기화 스크립트는 `APP_DB_USER`를 `NOSUPERUSER NOCREATEDB NOCREATEROLE` 로그인 role로 만들고 이 프로젝트 DB·스키마를 소유하게 합니다. 앱과 Alembic은 이 role을 함께 사용하며 다른 DB 관리나 서버 파일 접근 권한을 주지 않습니다. 초기화에서 SQL 식별자·비밀번호를 안전하게 인용하고 비밀번호를 명령행 인자·출력에 넣지 않습니다. 이 스크립트는 빈 DB 볼륨에서만 실행하며 기존 볼륨의 role·비밀번호를 환경변수 변경만으로 갱신했다고 간주하지 않습니다. 관리용 비밀번호를 별도로 두는 비용은 앱 프로세스에 DB superuser 권한을 주지 않기 위한 것입니다.

세션 604800초·로그인 제한·해시 정책은 코드의 이름 있는 상수로 두고 이 단계에서는 관리자 설정 테이블을 만들지 않습니다. [목적별 LLM 설정](llm-execution.md#5-2-목적별-설정-관리)은 별도 테이블에서 관리합니다. 키는 서버 프로세스 환경에서만 읽고 모델은 자동 등록하지 않습니다.

로컬 비밀 설정과 개인 export·백업은 Git에서 제외합니다. 기반 구현에서 `/.local/`을 제외하고 개발용 export와 백업을 각각 `.local/knowledge-export/`, `.local/backups/`에 배치합니다. 공개 fixture는 별도 테스트 폴더에 둡니다. `.env`·새 백업 파일 권한은 `0600`, 개인 자료 디렉터리는 `0700`으로 생성하고 기존 사용자 폴더 권한은 임의 변경하지 않습니다.

## 5. Compose와 시작·복구 계약

- `app`은 컨테이너의 `0.0.0.0:8000`에서 수신하고 호스트에는 `127.0.0.1:18080:8000`으로만 공개합니다. Vite 개발 서버도 loopback에만 바인딩합니다.
- `db`에는 호스트 `ports`를 정의하지 않습니다. 운영·개발·테스트 Compose 프로젝트와 볼륨 이름을 분리합니다.
- `app`, `db`에 `restart: unless-stopped`를 적용합니다. app의 정상 종료 유예는 `stop_grace_period: 45s`이며, 강제 종료로 미완료가 남으면 기존 입력·시도·예약을 보존하고 lease 만료 뒤 회수합니다. WSL 재시작 후 Docker·기존 컨테이너 복구는 확인했습니다. 터미널 종료 후 앱 접속 유지·Windows 재부팅 후 자동 시작은 사용자 수동 검증으로 확인했고 후속 기능 구현 뒤 운영 단계에서 재검증합니다.
- DB는 `pg_isready -h 127.0.0.1`로 TCP 수신 상태를 검사합니다. 초기화 스크립트 실행 중인 임시 Unix socket 서버를 준비 완료로 판단하지 않습니다. 최초 `compose up`에서는 `depends_on: condition: service_healthy`로 기다리며, Docker 데몬 재시작 때 이 순서가 보장된다고 가정하지 않습니다. [PostgreSQL 공식 이미지의 초기화 동작](https://github.com/docker-library/postgres/blob/master/docker-entrypoint.sh)
- export bind mount는 `read_only: true`, `bind.create_host_path: false`로 설정합니다. 설치 과정에서 빈 디렉터리를 명시적으로 만들며 경로 오타로 새 폴더가 자동 생성되지 않게 합니다.
- app 프로세스는 `APP_UID:APP_GID`로 실행하여 호스트 소유자의 `0700` export 폴더도 읽을 수 있게 합니다. 임의 UID로 실행한 뒤 원본 폴더를 `0777`로 열지 않습니다. 실제 Vault 폴더 소유자가 다르면 읽기 권한을 확인한 뒤 등록하고 기존 폴더를 자동 chown하지 않습니다.
- DB 영속 볼륨은 PostgreSQL 18 Official Image의 `/var/lib/postgresql`에 연결합니다. 기본 `PGDATA`는 `/var/lib/postgresql/18/docker`이며 과거 버전의 `/var/lib/postgresql/data` mount 예시를 재사용하지 않습니다. [공식 이미지 설명](https://hub.docker.com/_/postgres)

최초 실행과 스키마 업데이트는 **DB 시작·health 대기 → migration → app 시작** 순서입니다. DB health는 최대 60초 기다리고, 시간 초과·DB 시작 실패·migration 실패 시 후속 단계를 실행하지 않습니다. `run --no-deps` 자체는 DB 준비를 기다리는 용도로 사용하지 않습니다. 아래는 로컬 관리자 초기 설정까지의 흐름입니다. 마지막 명령은 사용자가 TTY에서 명시적으로 실행하며 자동 기동 절차에 넣지 않습니다. 현재 실행 명령은 운영 문서를 따릅니다. subshell의 `set -e`로 실패 시 다음 명령을 중단하며 호출한 대화형 셸에는 옵션을 남기지 않습니다. [Compose 대기 옵션](https://docs.docker.com/reference/cli/docker/compose/up/)

```bash
(
  set -e
  docker compose up -d --wait --wait-timeout 60 db
  docker compose run --rm --no-deps app alembic upgrade head
  docker compose up -d app
  docker compose exec app python -m personal_learning_app.admin init
)
```

업데이트에서는 기존 app을 중지하고 백업을 확보한 뒤 새 이미지로 migration합니다. migration 실패 시 앱을 준비 상태로 표시하지 않고 자동 downgrade·DB 초기화·볼륨 삭제를 하지 않습니다. 새 스키마가 적용된 DB에 구버전 이미지만 되돌리는 것을 복구로 안내하지 않습니다.

자동 재시작에서는 migration·관리자 초기화·데이터 seed를 실행하지 않습니다. 앱은 DB 접속이 안 되어도 HTTP 프로세스를 띄워 liveness를 제공하고 DB 의존 API는 503으로 차단합니다. DB가 복구되고 스키마가 맞으면 다음 readiness 검사·요청에서 다시 연결합니다. 오래된 연결은 풀 검사로 버리고, 읽기·쓰기에 실패한 트랜잭션은 rollback합니다. 실패한 변경 요청을 클라이언트에 숨기고 자동 재실행하지 않습니다.

Compose의 시작 순서 제어는 초기 시작을 돕는 기능입니다. 실행 중 DB 중단·복구는 애플리케이션이 처리해야 합니다. [Docker 시작 순서 문서](https://docs.docker.com/compose/how-tos/startup-order/)

## 6. DB·migration·상태 확인

Alembic만 스키마를 변경하며 `metadata.create_all()`을 운영 시작 경로에서 호출하지 않습니다. 빈 baseline에 이어 `0002_admin_credentials`에서 관리자 자격과 세션 테이블을, `0003_login_limits`에서 로그인 시도 제한 테이블을 추가합니다. `0004_knowledge_storage`는 3단계 내부 반영 함수가 사용하는 지식 테이블·제약을, `0005_import_tokens`는 import 전용 토큰과 scope 권한을 추가합니다. `0006_learning_identities`는 4단계의 Learning Unit·Recipe identity 두 테이블만 추가하며 행을 seed하지 않습니다. `0007_quiz_generation`은 날짜별 세션·생성 작업과 최소 전역 복구 상태를 추가합니다. 이 migration은 기술용 `learning_control(id=1)` 행만 초기화하며 세션/작업·개인 지식·학습 이력·LLM 설정을 seed하지 않습니다. 생성 작업을 복원 준비의 보류 대상에 포함합니다. `0008_quiz_items`는 슬롯·비공개 문항·전체 Claim 근거의 테이블·제약을 빈 상태로 추가하고 불변 지식 버전과 연결합니다. `0009_quiz_responses`는 빈 답변 원본 테이블과 전역 접수 순번을 추가합니다. `0010_grading_jobs`는 주관식 채점 작업과 복원 보류의 테이블·제약을 빈 상태로 추가합니다. `0011_grading_outcomes`는 응답당 불변 채점 결과 테이블과 점수/미채점·version·JSON 제약을 빈 상태로 추가합니다. 기존 답변을 자동 채점하거나 결과를 seed하지 않습니다. `0012_learning_events`는 빈 불변 학습 이벤트 테이블과 전역 원본/게시 version의 0 초기값·정합성 제약을 추가합니다. 기존 채점 결과를 이벤트로 자동 보충하지 않습니다. `0013_learning_replay`는 단일 미완료 replay 작업의 partial UNIQUE 인덱스와 상태/target/token/lease/복원 제약을 빈 테이블로 추가합니다. 기존 이벤트의 작업을 자동 seed하지 않습니다. 학습 계산·영속 작업과 복원 스키마에 이어 `0018_llm_policies`에서 목적별 설정 테이블을 빈 상태로 추가합니다. 스키마 적용이나 정책 저장은 유료 작업을 시작하지 않습니다. 모델의 metadata는 migration 비교에 사용하며 기동 시 테이블·관리자 행을 생성하지 않습니다.

동시에 실행된 migration 명령은 같은 PostgreSQL advisory lock을 획득한 한 연결에서 순차 처리합니다. 잠금 대기는 최대 30초이며 실패하면 명령을 실패로 종료합니다. Alembic에 전달한 동일 연결에서 잠금을 유지하고, 트랜잭션이 끝나도 연결 수명 동안 보호되는 session advisory lock을 사용합니다. 소스의 migration head는 하나로 유지합니다.

요청·CLI 작업마다 독립적인 SQLAlchemy `Session`을 만들고 작업이 끝나면 닫습니다. 여러 스레드·작업이 `Session`을 공유하지 않습니다. 변경은 서비스의 명시적 트랜잭션에서 commit/rollback하며 응답 직렬화 이후의 묵시적 commit에 의존하지 않습니다. [SQLAlchemy 세션 수명·동시성 규칙](https://docs.sqlalchemy.org/en/21/orm/session_basics.html)

| 경로 | 성공 | 실패·주의 |
|---|---|---|
| `GET /health/live` | 프로세스가 응답하면 200 | DB·관리자·외부 API 확인 없음 |
| `GET /health/ready` | DB 쿼리 성공, Alembic revision이 실행 코드의 head와 정확히 일치하면 200 | 연결 불가·미적용·더 새로운/알 수 없는 revision이면 503 |

readiness는 요청마다 현재 상태를 확인하고 DB·스키마를 생성하거나 수정하지 않습니다. DB 의존 API도 DB 및 스키마 준비 조건을 확인하여 readiness를 별도로 호출하지 않은 요청이 잘못된 스키마로 진행하지 못하게 합니다. 관리자 미설정은 DB 장애가 아니므로 readiness를 실패시키지 않으며 인증 API에서 별도로 표시합니다.

health 응답은 `{"status":"ok"}` 또는 `{"status":"unavailable","code":"DATABASE_UNAVAILABLE"}`처럼 최소 정보만 제공합니다. readiness에는 `SCHEMA_NOT_READY`도 사용할 수 있습니다. 접속 정보·SQL·스택·실제 파일 경로는 응답에 포함하지 않습니다. health GET은 세션·작업·비용·학습 데이터를 변경하지 않습니다.

## 7. 관리자와 인증 데이터

아래 시각은 모두 PostgreSQL `TIMESTAMPTZ`·UTC입니다. 관리자와 로그인 제한은 각각 하나의 행만 허용합니다.

현재 아래 세 테이블과 세션 발급·조회·로그아웃·로컬 재설정을 구현했습니다. 관리자·시도 제한 행은 migration이나 앱 기동에서 생성하지 않으며, 각각 로컬 초기 설정·첫 로그인 요청에서 생성합니다.

| 테이블 | 주요 필드·제약 | 책임 |
|---|---|---|
| `admin_credentials` | `id SMALLINT PRIMARY KEY CHECK (id = 1)`, `password_hash TEXT NOT NULL`, `credential_version BIGINT NOT NULL CHECK (credential_version > 0)`, `created_at`, `updated_at` | 관리자 1명. 행이 없으면 미설정 |
| `admin_sessions` | `token_hash BYTEA PRIMARY KEY CHECK (octet_length(token_hash) = 32)`, `admin_id` FK, `credential_version`, `csrf_token TEXT NOT NULL`, `created_at`, `expires_at`, `CHECK (expires_at > created_at)` | 서버 세션·고정 만료·CSRF 값. `expires_at`에 정리용 인덱스 |
| `auth_login_limits` | `id SMALLINT PRIMARY KEY CHECK (id = 1)`, `window_started_at`, `attempt_count INTEGER NOT NULL CHECK (0 <= attempt_count AND attempt_count <= 5)` | 재시작으로 사라지지 않는 로그인 시도 제한 |

외래키·version·시각 필드는 모두 `NOT NULL`이며 세션의 `credential_version`도 양수로 제한합니다. 로그인 제한 행은 최초 요청에서 `INSERT ... ON CONFLICT DO NOTHING` 후 잠그므로 동시 첫 요청도 같은 제한을 적용받습니다.

서버는 세션마다 `secrets.token_urlsafe(32)`로 새 세션 토큰과 별도 CSRF 토큰을 생성합니다. 세션 쿠키 원문은 DB에 저장하지 않고 SHA-256 digest로 조회합니다. 높은 엔트로피의 세션 토큰 조회에는 느린 비밀번호 해시를 적용하지 않습니다. CSRF 토큰은 서버 세션에 보관하고 인증된 응답으로 전달하는 synchronizer token 방식입니다. CSRF 토큰만으로 로그인할 수 없으며 원문 세션 토큰과 별개입니다. 두 토큰 모두 URL·로그에 넣지 않습니다.

만료·삭제·자격 version이 맞지 않는 세션은 인증에 실패합니다. 로그아웃은 해당 세션 행을 삭제하고, 비밀번호 재설정은 모든 세션을 삭제합니다. 로그인 성공 시 현재 요청이 제시한 기존 세션은 폐기하고 새 세션으로 교체합니다. 다른 브라우저의 유효한 세션은 유지하며 만료 행 정리는 로그인 등 명시적인 변경 트랜잭션에서 수행합니다. GET 조회에서 세션을 연장·정리하지 않습니다.

로그인에서 만료 행을 정리할 때는 `FOR UPDATE SKIP LOCKED`로 다른 작업이 잠근 행을 건너뛰어 세션 교체·로그아웃 사이의 잠금 순환을 피합니다. 남은 만료 행은 다음 로그인에서 정리하며, 행이 아직 남아 있어도 DB 시각으로 만료를 검사하여 인증을 거부합니다.

### 비밀번호와 로컬 명령

비밀번호는 11~128 Unicode 코드 포인트, UTF-8 최대 1024 bytes로 제한합니다. 문자 종류 조합을 강제하지 않고 공백·한글·붙여넣기를 허용합니다. 입력을 trim·Unicode 정규화하거나 잘라 저장하지 않습니다. 관리자 초기 설정과 로그인에 같은 최대 길이 검증을 적용합니다.

해시는 `pwdlib`의 Argon2id를 사용합니다. 초기 비용은 메모리 65536 KiB·반복 3·병렬도 4로 정하고 salt·알고리즘·비용이 포함된 PHC 문자열을 저장합니다. 현재 비용의 컨테이너 측정 결과는 운영 문서에 기록합니다. 기동 시 매번 해시하거나 임의로 비용을 낮추지 않으며, 변경이 필요하면 측정 근거와 함께 조정합니다. [FastAPI의 pwdlib·Argon2 안내](https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/)

`python -m personal_learning_app.admin init`은 TTY에서 두 번 숨김 입력받고 관리자 행이 없을 때만 삽입합니다. 동시 초기 설정은 PK 제약으로 한 번만 성공하고, 이미 설정됐으면 오류로 종료합니다. CLI는 비밀번호 인자·환경변수·파일·비대화형 stdin 입력을 지원하지 않습니다. 이미지·migration·컨테이너 재시작에서 이 명령을 자동 실행하지 않습니다.

`python -m personal_learning_app.admin reset-password`는 로컬 터미널에서 재설정 의사를 확인하고 새 비밀번호를 두 번 숨김 입력받습니다. 한 트랜잭션에서 관리자 행을 잠그고 해시 교체·`credential_version` 증가·모든 세션 삭제를 처리합니다. 중간 실패 시 전부 rollback하고, 앱의 학습 이력·설정·지식 데이터는 변경하지 않습니다. 관리자가 없으면 초기 설정 명령을 안내하고 실패합니다.

## 8. 인증 API와 화면 흐름

| API | 요청·성공 응답 | 주요 실패 |
|---|---|---|
| `GET /api/v1/auth/session` | 미인증도 200. `authenticated`, `admin_configured`; 유효 세션이면 `expires_at`, `csrf_token` 추가 | DB/스키마 미준비 503 |
| `POST /api/v1/auth/login` | JSON `{"password":"..."}`. 성공 200, 새 쿠키와 `authenticated=true`, `expires_at`, `csrf_token` | 미설정 503, 잘못된 비밀번호 401, 제한 429 |
| `POST /api/v1/auth/logout` | JSON `{}`와 `X-CSRF-Token`. 성공 204, 세션 삭제와 쿠키 제거 | 세션 무효 401, Origin·CSRF 위반 403 |
| 이후 추가되는 개인 데이터 API | 유효 관리자 세션 필수. 변경 요청은 CSRF·Origin 검증 추가 | 미인증 401, DB/스키마 미준비 503 |

앱 첫 화면은 세션 GET으로 상태만 확인합니다. 미설정이면 로컬 초기 설정 방법을 안내하고, 설정됐지만 미인증이면 비밀번호 입력창을 보여 줍니다. 로그인 성공 후 CSRF 토큰은 프론트엔드 메모리에 보관하고 새로고침 시 세션 GET으로 다시 받습니다. 쿠키·CSRF 토큰을 `localStorage`나 `sessionStorage`에 복사하지 않습니다.

로그아웃·401에서 화면의 개인 데이터와 CSRF 값을 제거합니다. 503은 장애 안내와 재시도 상태로 표시하고 비밀번호 오류나 확정 로그아웃으로 처리하지 않습니다. 입력창에는 label·키보드 제출·`autocomplete="current-password"`를 적용하며 오류는 보조 기술에서도 인지할 수 있게 표시합니다. 인증 상태 조회·로그인·로그아웃에서 퀴즈 생성이나 유료 호출을 시작하지 않습니다.

인증 API는 `Cache-Control: no-store`를 사용합니다. 오류는 `{"error":{"code":"INVALID_CREDENTIALS","message":"비밀번호를 확인해 주세요."}}` 형태로 반환합니다. Pydantic 기본 검증 오류에 비밀번호 입력값이 들어가지 않게 인증 입력 오류를 변환하며 오류 추적·로그에도 원문 body를 남기지 않습니다.

로그인 JSON body는 스트리밍 수신 중 최대 4 KiB로 제한하고 Content-Length만 신뢰하지 않습니다. 비밀번호가 지나치게 긴 요청은 해시 전에 거부합니다. 상태 변경 API는 `application/json`만 허용하고 나머지는 415로 반환합니다. 잘못된 입력은 422, 크기 초과는 413으로 구분합니다.

지식 관리·가져오기 API도 같은 JSON 읽기·DB 준비 확인·Origin·세션/CSRF 검사를 재사용합니다. 공통 JSON 읽기는 중첩 객체를 포함한 중복 키를 거부하며 입력값을 오류에 넣지 않습니다. 지식 API는 401의 `AUTH_REQUIRED`, 크기 초과의 `INPUT_TOO_LARGE`를 사용하고 기존 인증 API의 오류 코드는 유지합니다. 두 API 모두 요청마다 4 KiB 스트리밍 상한을 적용합니다. 가져오기 POST의 body는 manifest ID만 받으며 실제 export bytes는 등록된 읽기 전용 폴더에서 검사합니다.

### 로그인 시도 제한과 동시 변경

단일 관리자 전체에 **DB 시각 기준 5분 동안 최대 5회** 로그인 시도를 허용합니다. 성공·실패 모두 횟수에 포함하고 성공으로 제한 창을 초기화하지 않습니다. 고정 창 경계에서는 최대 10회가 연속 허용될 수 있습니다. 단일 사용자·loopback 운영에서 우선 이 방식으로 시작하며 계정 영구 잠금은 두지 않습니다.

Origin·입력 형식 검증 후 `auth_login_limits` 행을 생성 또는 잠그고 창 초기화·시도 예약을 한 짧은 트랜잭션으로 commit합니다. 제한을 초과하면 비밀번호 해시 검증 전에 429와 남은 창의 `Retry-After` 초를 반환합니다. 프로세스 재시작이나 동시 요청으로 제한을 초기화·우회하지 못하게 합니다. 클라이언트 IP와 `X-Forwarded-For`를 인증 근거로 사용하지 않습니다.

해시 계산 중 DB 트랜잭션을 붙잡지 않습니다. 검증 당시 읽은 `credential_version`을 로그인 성공 트랜잭션에서 다시 확인하고 변경됐으면 세션을 발급하지 않습니다. 로그인 성공 처리·인증된 변경 요청은 관리자 행을 공유 잠금한 뒤 세션 행을 잠그고, 같은 트랜잭션에서 인증 재검사와 DB 변경을 마칩니다. 일반 변경 요청의 세션 행은 공유 잠금하고, 로그인 시 교체할 기존 세션과 로그아웃 대상은 배타 잠금합니다. 재설정은 관리자 행의 배타 잠금을 먼저 획득합니다. 잠금 순서는 **관리자 → 세션 → 업무 데이터**로 통일합니다. 시도 제한 예약은 이보다 앞선 별도 트랜잭션에서 끝냅니다.

따라서 먼저 인증된 변경이 진행 중이면 재설정·로그아웃은 그 commit까지 기다리고, 무효화가 먼저 commit됐으면 뒤 요청은 변경을 수행하지 못합니다. 외부 호출·대기 중에는 이 잠금을 유지하지 않습니다. 이미 허가된 읽기 응답·등록된 비동기 작업을 비밀번호 재설정으로 소급 취소하지 않습니다.

현재 `require_admin_session`이 호출자 소유 트랜잭션에서 관리자/세션 잠금과 DB 시각 기준 유효성을 검사하고 `require_csrf`가 CSRF를 검사합니다. 로그아웃은 세션 배타 잠금, scope 관리 API는 세션 공유 잠금을 사용합니다. scope의 POST/PATCH는 변경 전과 commit 직전에 인증·만료·CSRF를 확인하며 중간 만료도 변경 전체를 rollback합니다. 조회는 세션을 갱신하거나 정리하지 않습니다.

가져오기 POST는 점유를 기록하는 시작 트랜잭션과 지식을 반영하는 최종 트랜잭션을 분리합니다. 두 트랜잭션 모두 같은 인증 공유 잠금·commit 직전 검사를 적용하고, 그 사이 파일 검사에서는 연결·잠금을 반환합니다. 관리자 세션 경로에서 파일 검사 중 로그아웃·비밀번호 재설정이 먼저 완료되면 최종 인증이 실패해 지식을 반영하지 않습니다. Bearer 경로는 이 동작과 별개이며 토큰의 명시적 폐기로 반영 권한을 무효화합니다. 시작 시 이미 commit한 `SYNCING` 의도는 보존하며 만료된 점유의 회수와 재요청 규칙은 [지식 가져오기 설계](knowledge-sync.md)를 따릅니다.

가져오기 POST의 전용 Bearer 경로는 관리자 세션과 별개입니다. 단일 Authorization만 사용하고 Cookie·Origin 혼용을 거부하며 허용 scope를 검사합니다. 시작/최종 반영은 관리자 존재 → 토큰 공유 잠금 → 업무 데이터 순서로 인증하고 폐기는 토큰 배타 잠금을 사용합니다. 파일 검사 중 연결·잠금을 반환하고 commit 직전 재검사를 수행하는 구조는 관리자 경로와 같습니다. scope 관리·이력·출제 자격 조회의 Bearer 거부는 유지합니다. 로컬 발급·목록·폐기와 비밀 파일 계약은 [지식 가져오기 설계](knowledge-sync.md)를 따르며 토큰 수명은 관리자 비밀번호 재설정과 분리합니다.

## 9. 쿠키·Origin·CSRF와 노출 경계

| 쿠키 속성 | 값 |
|---|---|
| 이름 | `pla_session` |
| `HttpOnly` | `true` |
| `SameSite` | `Strict` |
| `Path` | `/` |
| `Domain` | 지정하지 않는 host-only 쿠키 |
| `Max-Age` | 로그인 시 604800초 |
| `Expires` | 서버 DB의 `expires_at`과 같은 UTC 시각 |
| `Secure` | `APP_ORIGIN`이 HTTPS이면 true. 현재 로컬 HTTP 구성에서는 false |

로그인 발급 시각부터 정확히 168시간 고정 만료하며 응답마다 쿠키를 재발급하지 않습니다. 서버는 DB 시각으로 만료를 검사하고 브라우저의 만료 처리만 믿지 않습니다. 쿠키 삭제는 동일한 이름·Path·Domain 범위로 수행합니다. HTTP 로컬 쿠키 설정을 LAN·인터넷 공개 설정으로 재사용하지 않습니다. [쿠키 속성 설명](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie)

로그인을 포함한 브라우저 상태 변경 요청은 `Origin`이 `APP_ORIGIN`과 정확히 일치해야 합니다. 누락·`null`·다른 scheme/host/port·복수 Origin은 403으로 거부합니다. `localhost`와 `127.0.0.1`을 자동으로 같은 Origin으로 취급하지 않습니다. 개발 proxy가 브라우저의 Origin을 운영 Origin으로 바꿔 검사를 우회하지 않게 합니다.

로그인 전에는 세션 CSRF 토큰이 없으므로 정확한 Origin 검사와 JSON 전용 입력으로 login CSRF를 차단합니다. 로그인 이후 모든 브라우저 변경 요청은 Origin과 세션의 `X-CSRF-Token`을 함께 검사하고 토큰 비교에는 `secrets.compare_digest`를 사용합니다. GET/HEAD는 개인 데이터·인증 상태를 변경하지 않습니다. CSRF 토큰을 URL query로 받거나 SameSite만으로 검사를 대체하지 않습니다. [OWASP CSRF 지침](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)

운영·개발 모두 브라우저는 같은 Origin을 사용하므로 CORS 허용 헤더를 추가하지 않습니다. 다른 Origin의 credential 요청은 허용하지 않으며 wildcard 허용도 사용하지 않습니다. Host는 구성한 loopback 호스트와 health 검사에 쓰는 loopback 호스트만 허용하여 임의 도메인으로의 접근을 차단합니다. 신뢰할 reverse proxy가 없는 현재 구성에서는 forwarded host·proto·client IP를 신뢰하지 않습니다.

3단계의 import 전용 토큰은 별도 API 권한으로 구현합니다. 이를 핑계로 관리자 세션 API 전체에 CSRF·Origin 예외를 만들지 않습니다. DB 관리자 도구·개발 서버·테스트 DB를 외부에 공개하지 않습니다.

## 10. 관측·백업과 복구 경계

stdout/stderr에 시각·레벨·요청 ID·경로·상태·처리 시간·오류 코드를 포함한 구조화 로그를 남깁니다. 예외의 종류와 스택 위치(파일·줄 번호·함수 이름)는 기록하되 예외 메시지·지역변수·소스 본문은 제외합니다. 비밀번호·Cookie·Set-Cookie·Authorization·CSRF 토큰·접속 URL·요청 body·개인 지식 원문은 기록하지 않습니다. 오류 응답에 설정 객체나 DB 예외 원문을 전달하지 않습니다. 앱 시작 실패·DB 미준비·schema 미준비를 서로 구분합니다.

기반 단계에서 `pg_dump`의 custom format으로 앱 DB 전체를 백업하고 별도 Compose 프로젝트·볼륨의 격리 DB에 복원합니다. 백업은 인증·학습·작업·비용을 포함한 개인 자료이며 Git에 넣지 않습니다. 비밀번호는 명령행 문자열에 넣지 않고 기존 DB 컨테이너의 접속 환경을 사용합니다. 실패 시 불완전한 파일을 성공 백업으로 표시하지 않습니다.

운영 도구 `scripts/manage-db.py`는 호스트 Python 3.10 이상에서 실행합니다. 백업은 `.local/backups/`의 새 `0600` 파일로 만들고 완료 후 게시합니다. 복원은 대상 프로젝트를 입력받지 않고 새 `pla-restore-...` 프로젝트의 DB만 생성합니다. `pg_restore --single-transaction --no-owner --no-privileges`로 앱 전용 role에 전체 스키마·데이터를 복원하며 서버 공통 role·ACL은 옮기지 않습니다. 실패·취소 시 해당 격리 DB를 중지하고 원본·백업은 보존합니다. 호환되는 코드로 이미지 빌드·명시적 migration·대화형 복원 준비·비밀번호 재설정을 순서대로 실행하도록 안내하고 웹 앱은 자동 시작하지 않습니다.

복원된 DB에서는 로컬 `personal_learning_app.recovery prepare-restore`로 전체 import 토큰 폐기·scope 차단·진행 중 점유 초기화를 수행하고, `reset-password`를 실행하여 복원 시점의 모든 세션을 무효화합니다. 백업을 롤백하면 과거 세션과 토큰도 되살아날 수 있으므로 이 순서를 생략하지 않습니다. 격리 복원 데이터는 운영에 합치지 않으며 운영 볼륨을 삭제하지 않습니다.

지식·실행자 토큰의 복원 준비는 [지식 가져오기 설계](knowledge-sync.md)의 복원 계약을 따릅니다. 한 트랜잭션에서 처리하며 실패하면 앱을 시작하지 않고, 필요한 권한만 새 파일로 발급합니다. 각 scope는 최신 전체 상태를 내보낸 새 revision의 FULL 성공 반영 후에만 출제를 재개합니다. 비밀번호 재설정은 실행자 토큰 폐기나 Vault 최신 상태 확인을 대신하지 않습니다. 실제 Vault의 최신성과 앱 중지 여부는 운영자가 확인하며 CLI가 자동 검증하지 않습니다.

[운영 문서](../operations.md#백업-보관과-복원-점검)에 수동 백업 주기·보관·격리 점검 절차를 정의합니다. 복원 점검은 작업·비용 계획 조회에서 멈춥니다. 실제 복구에서는 작업 재개와 비용 대조에 각각 별도 승인이 필요합니다. 전체 기능 구현 후 Windows 재부팅과 접속 유지 검증은 별도로 진행합니다.

## 11. 구현 단위와 검증

| 작업 단위 | 산출물 | 필요한 검증 |
|---|---|---|
| 실행 기반 | 최소 FastAPI·React, 잠금 파일, app·db Compose, baseline, `.env.example`, 기본 CI, 운영 문서 시작 | 잠금 설치·이미지 빌드, UI/정적/API 경로 분리, 실제 PostgreSQL에서 baseline·head 확인, DB 초기화 지연 중 migration 미실행·health 대기 실패 시 후속 실행 중단, migration 실패 시 app 시작 중단, DB 중단 시 503·복구 후 200, DB 포트 미공개·export 읽기 전용 |
| 초기 설정·재설정 | 인증 migration, 해시 도구, 로컬 CLI | 순차·동시 init 시 기존 비밀번호 보존, 숨김 입력·길이, 해시 확인, reset 실패 rollback·성공 시 세션 전체 무효화·업무 데이터 보존 |
| 로그인·세션·보호 | 인증 API, 로그인 UI, 쿠키·CSRF·Origin·시도 제한 | 성공·실패·미설정, 7일 경계·재시작 유지, 로그아웃·reset 동시성, 동시 5회 제한과 재시작, 크기·입력·비밀값 비노출 |
| 기본 운영 검증 | 실제 설치·백업·격리 복원·업데이트 문서 | 백업 복원, 복원 세션 무효화, 컨테이너 재시작 후 데이터·세션 유지, Windows 브라우저 접속 |

CI는 실제 실행 코드와 함께 구성합니다. Python은 Ruff 검사·pytest, 프론트엔드는 타입 검사·린트·빌드, DB 통합 테스트는 운영과 같은 PostgreSQL 메이저 버전을 사용합니다. 핵심 제약·잠금·만료·시도 제한을 SQLite나 모의 객체만으로 검증하지 않습니다. 각 테스트 실행의 DB를 분리하고 운영 DB URL에 테스트를 실행하지 않게 합니다.

쿠키와 Origin 정책은 API 단위 테스트 외에 실제 Chromium에서 로그인·새로고침·재접속·로그아웃과 다른 Origin 요청을 검증합니다. 이 검증에 사용하는 `playwright==1.65.2`는 Python 개발 의존성으로만 설치합니다. 테스트 이미지에 Chromium headless shell과 OS 라이브러리를 설치하고 운영 이미지에는 넣지 않습니다. 브라우저 trace·스크린샷에 비밀값이 남지 않게 하고 CI 산출물을 공개 개인 자료 저장소로 사용하지 않습니다.

이 단계의 테스트는 실제 Vault·LLM 키 없이 실행합니다. 최소 실행 기반을 통과해도 인증·백업·Windows 접근 검증이 남아 있으면 2단계를 완료로 표시하지 않습니다. Windows 브라우저와 재부팅 검증을 실행할 수 없으면 서버 측 근거와 미검증 항목을 분리하여 보고합니다.

## 12. 설계 초안 작성 시 확인한 환경

다음은 호스트 명령으로 확인한 상태이며 위 앱 구성의 실행 성공을 의미하지 않습니다.

| 확인 항목 | 관측 결과 |
|---|---|
| 호스트 Python | `Python 3.10.12` |
| 호스트 Node.js | `v22.22.3` |
| Docker 클라이언트·서버 | 모두 `29.1.3`. 제한된 실행 환경에서는 소켓 권한 오류가 있었고, 승인된 읽기 전용 조회에서는 서버 연결 확인 |
| Docker Compose | `v5.0.0` |
| 애플리케이션 | 설계 초안 당시 미구현. 이후 실행 기반·설정·잠금 파일을 구현하고 로컬 검증 |
| Windows↔WSL 브라우저·자동 시작 | 미검증 |

설계와 실제 환경의 차이는 컨테이너·프로젝트 전용 개발 환경으로 해결했습니다. 호스트 Python·Node·Docker 설정은 변경하지 않았으며 앱 의존성 설치·빌드는 컨테이너에서 수행했습니다. 실행 기반 검증 결과와 남은 인증·운영 항목은 운영 문서에서 관리합니다.

## 공식 기술 자료

- [PyPI 패키지 메타데이터: FastAPI](https://pypi.org/pypi/fastapi/json), [Uvicorn](https://pypi.org/pypi/uvicorn/json), [SQLAlchemy](https://pypi.org/pypi/SQLAlchemy/json), [Alembic](https://pypi.org/pypi/alembic/json), [Psycopg](https://pypi.org/pypi/psycopg/json)
- [PyPI 패키지 메타데이터: Pydantic](https://pypi.org/pypi/pydantic/json), [pydantic-settings](https://pypi.org/pypi/pydantic-settings/json), [pwdlib](https://pypi.org/pypi/pwdlib/json), [pip-tools](https://pypi.org/pypi/pip-tools/json)
- [npm 패키지 메타데이터: React](https://registry.npmjs.org/react/latest), [React DOM](https://registry.npmjs.org/react-dom/latest), [TypeScript](https://registry.npmjs.org/typescript/latest), [Vite](https://registry.npmjs.org/vite/latest), [Vite React 플러그인](https://registry.npmjs.org/@vitejs%2fplugin-react/latest)
- [Pydantic 설정 관리](https://docs.pydantic.dev/latest/concepts/pydantic_settings/)
- [pip-tools 잠금 생성과 설치](https://pip-tools.pypa.io/en/latest/)
