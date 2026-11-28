# 로컬 실행과 개발·검증

이 문서는 WSL에서 `personal-learning-app`의 실행 기반을 설치하고, DB 스키마를 적용한 뒤 로컬 브라우저로 연결하는 절차를 설명합니다. 시작 순서는 **비밀 설정 생성 → 이미지 빌드 → DB 준비 대기 → migration → 앱 실행**입니다. 설정·보호 경계는 [실행·인증 설계](design/runtime-and-auth.md), 기능별 진행 상태는 [구현 계획](implementation-plan.md)을 따릅니다.

현재 제공하는 것은 React 로그인 화면, 인증·health API, 전용 PostgreSQL과 migration, 로컬 관리자 초기 설정·재설정입니다. 퀴즈·지식 가져오기는 후속 작업입니다. migration은 관리자 자격·세션·로그인 시도 제한 테이블을 생성하지만 관리자·시도 제한 행을 자동으로 만들지 않습니다. 실제 개인 학습 데이터를 넣는 단계가 아닙니다.

## 1. 실행 조건

- WSL2 Ubuntu에서 Docker Engine에 접근할 수 있어야 합니다. Docker Compose의 `!override` 병합 태그 지원이 필요하며 확인한 버전은 Docker `29.1.3`, Compose `v5.0.0`입니다.
- 설정 생성 도구는 WSL의 일반 사용자로 실행합니다. 호스트 Python 3.10 이상이면 충분하며 앱의 Python 3.14는 컨테이너 안에서 실행합니다.
- 앱 기본 포트는 `127.0.0.1:18080`, 개발 API는 `127.0.0.1:8000`, Vite는 `127.0.0.1:5173`입니다. 격리 검증 스크립트는 `127.0.0.1:18081`을 사용하므로 해당 포트가 비어 있어야 합니다.
- 기존 PostgreSQL·Redis를 재사용하지 않습니다. 앱 DB에는 호스트 포트를 공개하지 않습니다.

모든 명령은 저장소 루트에서 실행합니다. Docker 소켓에 접근할 수 없으면 Docker/WSL 실행 환경을 먼저 확인합니다. 이 프로젝트의 설치 도구는 호스트 Docker 권한·WSL 자동 시작·방화벽·시스템 Python을 변경하지 않습니다.

## 2. 최초 설정과 기동

```bash
python3 scripts/init-local-env.py
docker compose build app
```

설정 도구는 새 `.env` 파일에 DB 관리용·앱용 무작위 비밀번호와 현재 사용자의 UID/GID를 기록합니다. 비밀번호는 출력하지 않으며 파일 권한은 `0600`입니다. `.local/knowledge-export/`를 비어 있는 개발용 export 폴더로 만들고 새 개인 디렉터리 권한을 `0700`으로 제한합니다. 기존 `.env`를 발견하면 덮어쓰지 않고 실패합니다. `.env`와 `.local/`은 Git 및 이미지 빌드 컨텍스트에서 제외합니다.

이어 다음 순서로 실행합니다.

```bash
(
  set -e
  docker compose up -d --wait --wait-timeout 60 db
  docker compose run --rm --no-deps app alembic upgrade head
  docker compose up -d --wait --wait-timeout 60 app
)
```

DB health 대기나 migration이 실패하면 이후 명령은 실행하지 않습니다. `run --no-deps`만으로 DB 준비가 보장되는 것은 아닙니다. 앱 시작은 관리자 비밀번호 생성·스키마 변경·LLM 호출을 수행하지 않습니다.

브라우저의 목표 주소는 `http://localhost:18080`입니다. WSL 안에서는 다음 명령으로 서버 응답을 확인할 수 있습니다.

```bash
curl --fail http://localhost:18080/health/live
curl --fail http://localhost:18080/health/ready
```

둘 다 `{"status":"ok"}`를 반환하면 프로세스와 DB 스키마가 준비된 상태입니다. Windows 브라우저에서 실제 페이지가 열리는지는 해당 PC에서 별도로 확인해야 합니다.

### 관리자 비밀번호 초기 설정·재설정

이미지 빌드·migration·앱 기동을 마친 뒤, WSL의 일반 사용자 터미널에서 실행합니다.

```bash
docker compose exec app python -m personal_learning_app.admin init
```

비밀번호를 화면에 표시하지 않고 두 번 입력받습니다. 15~128 Unicode 코드 포인트·UTF-8 최대 1024 bytes이며 공백·한글을 보존합니다. DB에는 무작위 salt를 사용한 Argon2id 해시만 저장합니다. 이미 설정됐거나 동시에 다른 초기 설정이 먼저 성공했으면 기존 비밀번호를 바꾸지 않고 실패합니다. 명령을 다시 실행하거나 컨테이너를 재시작해도 기존 비밀번호를 초기화하지 않습니다.

잊어버린 비밀번호는 다음 명령으로 재설정합니다.

```bash
docker compose exec app python -m personal_learning_app.admin reset-password
```

`RESET`을 입력해 의사를 확인하고 새 비밀번호를 두 번 숨김 입력합니다. 관리자 행 잠금 아래 해시 교체·자격 버전 증가·모든 세션 삭제를 한 트랜잭션으로 처리하며 중간 실패 시 전체를 되돌립니다. 지식·학습 이력·설정은 변경하지 않습니다. 관리자가 없으면 먼저 `init`을 실행해야 합니다.

두 명령은 TTY와 비루트 사용자를 요구합니다. 비밀번호를 인자·환경변수·파일·파이프로 전달하지 않으며 `docker compose exec -T`를 사용하지 않습니다. `getpass`가 숨김 입력을 제공하지 못하면 입력을 진행하지 않고 실패합니다. 취소·입력 불일치·검증 실패는 DB 변경 없이 종료하며, DB·해시 예외 원문은 출력하지 않습니다.

비밀번호 설정 후 브라우저의 다시 확인 버튼을 누르면 로그인 화면으로 전환합니다. 로그인한 세션은 PostgreSQL에 저장하고 재설정 시 모두 삭제합니다.

### 브라우저 로그인과 세션

`http://localhost:18080`에서 관리자 비밀번호로 로그인합니다. 앱은 최초 접속·새로고침·다시 포커스될 때 `GET /api/v1/auth/session`으로 상태만 확인합니다. 관리자 미설정 상태에서는 로컬 초기 설정을 안내합니다. 로그인·인증 상태 확인은 퀴즈 생성이나 유료 LLM 호출을 시작하지 않습니다.

로그인은 발급 시점부터 정확히 7일 유지되며 조회·활동·앱 재시작으로 연장하지 않습니다. `pla_session`은 HttpOnly·SameSite=Strict·host-only 쿠키로 발급하고 DB에는 원문 대신 SHA-256 digest를 저장합니다. `APP_ORIGIN`이 HTTPS이면 Secure도 적용합니다. CSRF 토큰은 화면 메모리에만 보관하며 쿠키·CSRF를 localStorage나 sessionStorage에 저장하지 않습니다. 로그아웃은 현재 세션만, 로컬 비밀번호 재설정은 모든 세션을 무효화합니다.

로그인 시도는 DB 시각 기준 5분 동안 전체 5회로 제한합니다. 올바른 형식의 성공·실패 요청을 모두 세며 성공·프로세스 재시작으로 횟수를 초기화하지 않습니다. 초과 시 429와 `Retry-After`를 반환하고 해시를 검증하지 않습니다. 고정 시간 창의 경계에서는 짧은 시간에 최대 10회를 허용할 수 있습니다.

로그인·로그아웃 POST는 정확한 `Origin`과 JSON을 요구하며 로그아웃은 유효 세션·`X-CSRF-Token`도 검사합니다. `localhost`와 `127.0.0.1`은 다른 Origin이므로 설정한 주소로 접속합니다. 비밀번호 JSON은 스트리밍 중에도 최대 4 KiB로 제한합니다. Origin·CSRF 오류는 403, JSON 형식은 415/422, 크기 초과는 413입니다. 비밀번호·토큰 원문은 오류 응답이나 로그에 포함하지 않습니다.

401에서는 로그인 화면으로 돌아가고, 503·연결 실패에서는 장애와 재시도 상태를 표시합니다. 장애를 비밀번호 오류나 확정 로그아웃으로 처리하지 않으며 서버가 다시 준비되면 재시도 시 DB의 세션 상태를 조회합니다. 현재 인증이 필요한 변경 API는 로그아웃이며, 이후 개인 데이터 API는 같은 인증·잠금 계약을 적용해야 합니다.

## 3. 중지·재개·업데이트

```bash
docker compose stop
docker compose up -d --wait --wait-timeout 60
```

`stop`은 컨테이너와 데이터를 보존하며 명시적으로 중지한 상태를 유지합니다. `up`은 기존 컨테이너를 재개합니다. Docker 데몬이 다시 시작될 때는 `restart: unless-stopped`가 기존 서비스를 복구하지만, 삭제한 컨테이너를 새로 만들거나 migration을 대신하지 않습니다.

업데이트는 앱을 중지한 뒤 새 코드를 빌드하고 DB 준비·migration·앱 시작 순서로 진행합니다. 사용자 데이터를 보관하는 단계부터는 검증한 백업을 먼저 확보해야 합니다. 현재는 인증·백업·격리 복원 작업이 남아 있으므로 개인 데이터 운영 준비 완료로 취급하지 않습니다.

```bash
(
  set -e
  docker compose stop app
  docker compose build app
  docker compose up -d --wait --wait-timeout 60 db
  docker compose run --rm --no-deps app alembic upgrade head
  docker compose up -d --wait --wait-timeout 60 app
)
```

중지·빌드·DB 준비 대기·migration 중 하나라도 실패하면 후속 단계를 실행하지 않습니다. migration 실패 시 자동 downgrade·DB 초기화·볼륨 삭제를 하지 않습니다. DB 스키마가 바뀐 뒤 구버전 이미지만 실행하는 것을 복구 절차로 사용하지 않습니다. 운영 DB를 보존하려면 `docker compose down --volumes`를 실행하지 않습니다.

## 4. 개발 환경

개발도 API와 DB는 Compose 안에서 연결합니다. 테스트용 설정은 개발·운영 DB를 분리하기 위해 사용하고, 개발 API에는 `APP_ENV=development`를 적용합니다. `.env.test`가 없을 때 한 번 생성합니다.

```bash
python3 scripts/init-local-env.py --test
docker compose --env-file .env.test -p personal-learning-app-dev -f compose.yaml -f compose.dev.yaml build app
(
  set -e
  docker compose --env-file .env.test -p personal-learning-app-dev -f compose.yaml -f compose.dev.yaml up -d --wait --wait-timeout 60 db
  docker compose --env-file .env.test -p personal-learning-app-dev -f compose.yaml -f compose.dev.yaml run --rm --no-deps app alembic upgrade head
  docker compose --env-file .env.test -p personal-learning-app-dev -f compose.yaml -f compose.dev.yaml up -d --wait --wait-timeout 60 app
)
```

프론트엔드는 별도 WSL 터미널에서 실행합니다. nvm을 사용한다면 `frontend/.nvmrc`의 Node 버전으로 맞춥니다.

```bash
cd frontend
nvm install
nvm use
npm ci
npm run dev
```

`http://localhost:5173`에서 개발 화면을 엽니다. Vite는 `/api`, `/health`를 `127.0.0.1:8000`의 API로 proxy하며 브라우저의 Origin을 바꾸지 않습니다. CORS 예외나 DB 포트 공개를 추가할 필요가 없습니다. 백엔드 소스는 읽기 전용 bind mount로 연결하고 reload합니다. 의존성·migration·이미지 파일이 바뀌면 이미지를 다시 빌드합니다.

## 5. 로컬 검증과 CI

```bash
bash scripts/check-runtime.sh
```

이 스크립트를 GitHub Actions에서도 동일하게 실행합니다. `.env.test`가 없으면 새 비밀값으로 생성하고, 실행마다 `pla-test-runtime-...`이라는 별도 Compose 프로젝트를 만듭니다. 테스트 DB 이름은 `pla_test_`로 제한하며 테스트용 export 경로·읽기 전용 mount·관리용 비밀번호 미전달을 확인한 후 시작합니다.

검증 범위는 다음과 같습니다.

- 잠금 파일 기반 설치, React 타입 검사·린트·빌드, Python Ruff 검사·형식 검사
- 설정·Origin·비밀값 비노출·예외 로그·정적 경로 분리·설정 파일 보존에 대한 단위 테스트
- 실제 PostgreSQL의 미적용 스키마 차단·baseline 멱등성·advisory lock·제한된 앱 role·연결 풀 복구
- 관리자 초기 설정 경쟁·migration 반복 시 기존 해시 보존·재설정 행 잠금·전체 세션 삭제·삭제 실패 시 전체 rollback·업무 데이터 보존·인증 스키마 제약
- 실제 의사 터미널(PTY)의 숨김 입력·초기 설정·재설정, 파이프 입력 거부·미적용 스키마에서 입력 전 실패
- 인증 API의 쿠키·해시·7일 고정 만료·세션 교체·Origin/CSRF·요청 크기 제한·로그인 시도 제한·재설정/로그아웃 동시성·비밀값 비노출
- 실제 Chromium의 로그인 실패·성공·새로고침·같은 쿠키로 재접속·로그아웃·다른 Origin 차단·장애 복구·재설정 후 재인증·화면 만료 타이머
- HTTP 앱 기동·liveness/readiness·미구현 API와 asset의 404·비루트 사용자·export 쓰기 차단
- DB 중단 시 readiness 503·liveness 200, 재기동 후 앱을 재시작하지 않는 연결 복구

성공·실패와 관계없이 스크립트가 만든 프로젝트의 컨테이너·네트워크·볼륨만 정리합니다. 빌드 이미지와 로컬 `.env.test`는 남깁니다. 통합 테스트는 해당 격리 DB의 `public` 스키마를 초기화하므로 개인 데이터를 담은 DB에 직접 실행하지 않습니다. 실제 Vault·LLM 키·유료 호출은 사용하지 않습니다.

Playwright와 Chromium은 `test` 이미지에만 설치합니다. 최초 검증 빌드는 Debian OS 라이브러리와 Playwright 배포 브라우저를 추가 다운로드하며 호스트에는 설치하지 않습니다. 브라우저 테스트는 격리 DB와 가짜 비밀번호를 사용하고 컨테이너 내부 임시 loopback 서버에서 실제 React 빌드를 검증합니다. trace·스크린샷·영상·쿠키 저장 파일은 생성하지 않습니다.

## 6. 상태 확인과 문제 구분

```bash
docker compose ps
docker compose logs --tail 100 app db
```

| 증상 | 확인할 내용 |
|---|---|
| 앱 시작 전 설정 오류 | 필수 비밀값·예제 비밀번호·Origin 형식·export 폴더 존재 및 읽기 권한 확인. 오류 메시지에는 입력값 대신 필드 이름만 표시 |
| `DATABASE_UNAVAILABLE` | DB health·컨테이너 상태와 접속 설정 확인. DB 복구 후 readiness를 다시 조회 |
| `SCHEMA_NOT_READY` | 실행 이미지와 Alembic revision 일치 여부 확인 후 정식 migration 절차 수행 |
| DB 초기화 실패 | `db` 로그 확인. 초기화 스크립트는 빈 볼륨에서만 실행하므로 재시작이나 환경변수 수정만으로 비밀번호가 바뀌었다고 간주하지 않음 |
| 시작 화면은 열리지만 연결 실패 | `/health/live`와 `/health/ready`를 구분. 연결 확인은 10초 후 중단하고 재시도 버튼 표시. 새로고침은 상태 조회만 수행 |
| Windows에서만 연결 실패 | WSL 내부 HTTP 확인 결과와 Windows↔WSL 네트워크·자동 시작을 구분하여 확인 |

예외 로그에는 `exception_type`과 `stack`의 파일·줄 번호·함수 이름을 남기며 예외 메시지·지역변수·소스 본문은 제외합니다. 로그에는 비밀번호·세션/CSRF 토큰·인증 헤더·요청 body·접속 URL 원문을 남기지 않습니다. 설정·로그·DB 백업·개인 export를 PR이나 공개 사이트에 첨부하지 않습니다.

인증 거부는 서버가 발급한 `request_id`와 `error_code`로 원인을 연결합니다. DB·예상하지 못한 서버 오류도 민감한 예외 메시지 없이 종류와 스택 위치를 기록하며, 클라이언트에는 정해진 오류 코드와 안내만 반환합니다.

## 7. 검증 기록과 남은 항목

2026-11-28 WSL 환경에서 `scripts/check-runtime.sh`의 프론트엔드 검사·빌드, 단위 테스트 30개·PostgreSQL 통합 테스트 5개, 앱 기동·DB 중단/복구·비루트/읽기 전용 경계를 확인했습니다. 테스트 도구와 Node가 없는 `runtime` 이미지도 별도 테스트 프로젝트에서 UI·실제 JS asset·readiness를 제공하는 것을 확인했습니다. 개발 Compose와 Node 24 컨테이너의 Vite를 연결하여 소스 변환·동일 Origin API proxy도 확인했습니다.

별도 모의 검증으로 업데이트의 각 단계 실패 시 후속 명령 중단과 정상 실행 순서를 확인했습니다. 연결 확인의 성공·통신 실패·10초 초과·화면 해제·늦은 응답은 임시 Node 테스트에서 확인했으며 실제 브라우저 검증은 포함하지 않습니다.

같은 날 관리자 CLI·인증 migration을 추가한 최종 코드에서 전체 스크립트를 다시 실행하여 단위 테스트 50개·PostgreSQL 통합 테스트 18개와 프론트엔드 검사·빌드, HTTP 경계·DB 중단/복구를 통과했습니다. 실제 PostgreSQL에서 동시 초기 설정·반복 migration 시 기존 해시 보존, 재설정 잠금·모든 세션 삭제와 중간 실패 시 rollback·업무 데이터 보존을 확인했습니다. PTY 테스트에서는 초기 설정·재설정의 비밀번호가 출력되지 않는 것과 파이프 입력 거부·스키마 미준비 시 입력 전 실패를 확인했습니다. 테스트 컨테이너·네트워크·볼륨은 정리했습니다.

관리자 CLI의 해시 비용은 Python 3.14 WSL 컨테이너에서 고정된 가짜 비밀번호로 5회 측정했습니다. Argon2id 메모리 65536 KiB·반복 3·병렬도 4에서 해시 중앙값 29.96ms(29.11~43.44ms), 검증 중앙값 30.86ms였습니다. 측정 프로세스의 최대 RSS는 117012 KiB였으며 Python·ORM 등을 포함한 전체 프로세스 값으로, 해시 자체의 메모리 사용량과 구분합니다. 기기·부하에 따라 달라지는 로컬 측정값이며 현재 비용을 낮추지 않았습니다.

브라우저 인증을 추가한 최종 코드에서도 전체 스크립트를 실행했습니다. 단위 테스트 69개·통합 테스트 44개(실제 Chromium 4개 포함), Python·프론트엔드 검사·빌드와 앱 기동·DB 중단/복구를 통과했습니다. 실제 PostgreSQL에서 쿠키 digest·7일 고정 만료·현재 세션 교체·Origin/CSRF·전역 시도 제한·재설정/로그아웃의 경쟁 조건을 확인했습니다. Chromium에서는 로그인 실패·성공, 새로고침·재접속·로그아웃, 다른 Origin 요청 차단, 503 이후 세션 복구·비밀번호 재설정 후 재인증과 화면 만료 타이머를 확인했습니다. 화면 타이머는 브라우저 가상 시계로, 서버 만료 판정은 DB 시각과 실제 세션 행으로 각각 검증했습니다. 새 앱 인스턴스의 세션·시도 제한 유지와 비밀번호·저장 해시의 오류 응답/로그 비노출도 확인했으며 테스트 컨테이너·네트워크·볼륨은 정리했습니다.

Windows 브라우저 접속·재부팅 후 자동 시작, DB 백업·격리 복원, 실제 Vault 연동은 아직 검증하지 않았습니다. WSL 컨테이너의 Chromium 자동 검증과 Windows에서의 실제 사용 검증은 구분합니다. 해당 기능의 구현과 실제 확인 후 이 문서를 갱신합니다.
