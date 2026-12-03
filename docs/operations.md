# 로컬 실행과 개발·검증

이 문서는 WSL에서 `personal-learning-app`의 실행 기반을 설치하고, DB 스키마를 적용한 뒤 로컬 브라우저로 연결하는 절차를 설명합니다. 시작 순서는 **비밀 설정 생성 → 이미지 빌드 → DB 준비 대기 → migration → 앱 실행**입니다. 설정·보호 경계는 [실행·인증 설계](design/runtime-and-auth.md), 기능별 진행 상태는 [구현 계획](implementation-plan.md)을 따릅니다.

현재 코드는 React 로그인 화면, 인증·health·scope 관리·지식 가져오기/이력·출제 자격 조회 API, 전용 PostgreSQL과 migration, 로컬 관리자 초기 설정·재설정을 제공합니다. import 전용 토큰의 로컬 발급·목록·폐기와 Bearer 인증도 제공합니다. 로컬 복원 준비와 학습 단위·Recipe·날짜별 세션/생성 작업의 내부 저장 함수도 제공합니다. 퀴즈 API·작업 실행기·UI는 후속 작업입니다. migration은 인증·지식·학습 스키마와 기술용 전역 복구 행 하나를 생성하며 관리자·시도 제한 행·예제 지식·학습 이력·LLM 설정은 자동으로 넣지 않습니다. 기존 운영 앱에 반영하려면 아래 업데이트 절차로 이미지를 갱신해야 합니다.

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

둘 다 `{"status":"ok"}`를 반환하면 프로세스와 DB 스키마가 준비된 상태입니다. 해당 PC의 Windows 브라우저 접속·로그인과 WSL 재시작 후 로그인 유지까지 확인했습니다. 다른 PC의 네트워크·자동 시작 성공을 보장하는 결과는 아닙니다.

### 관리자 비밀번호 초기 설정·재설정

이미지 빌드·migration·앱 기동을 마친 뒤, WSL의 일반 사용자 터미널에서 실행합니다.

```bash
docker compose exec app python -m personal_learning_app.admin init
```

비밀번호를 화면에 표시하지 않고 두 번 입력받습니다. 11~128 Unicode 코드 포인트·UTF-8 최대 1024 bytes이며 공백·한글을 보존합니다. DB에는 무작위 salt를 사용한 Argon2id 해시만 저장합니다. 이미 설정됐거나 동시에 다른 초기 설정이 먼저 성공했으면 기존 비밀번호를 바꾸지 않고 실패합니다. 명령을 다시 실행하거나 컨테이너를 재시작해도 기존 비밀번호를 초기화하지 않습니다.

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

401에서는 로그인 화면으로 돌아가고, 503·연결 실패에서는 장애와 재시도 상태를 표시합니다. 장애를 비밀번호 오류나 확정 로그아웃으로 처리하지 않으며 서버가 다시 준비되면 재시도 시 DB의 세션 상태를 조회합니다. 로그아웃과 scope 관리의 POST/PATCH가 관리자 인증·Origin·CSRF 보호를 사용하며 이후 개인 데이터 API도 같은 인증·잠금 계약을 적용해야 합니다.

### scope 관리 API

현재 코드의 scope 관리 API는 `GET/POST /api/v1/knowledge/scopes`, `PATCH /api/v1/knowledge/scopes/{scope_key}`입니다. [요청·응답 계약](design/knowledge-sync.md)에 따라 관리자 세션으로 호출하며 변경 요청에는 정확한 Origin·CSRF 헤더와 JSON이 필요합니다. 관리 UI는 아직 제공하지 않습니다. Cookie·CSRF·Authorization을 명령행·로그·공유 자료에 넣지 않습니다.

등록은 export root 아래 상대 폴더만 지정하며 폴더가 아직 없어도 가능합니다. 등록·조회는 파일을 열거나 폴더를 만들지 않습니다. 경로 변경은 먼저 비활성화한 뒤 현재 `configuration_version`을 전달하며 stale version의 409는 최신 등록을 조회한 후 판단합니다. 경로 변경·미완료 import 취소로 차단된 scope를 재활성화해도 동기화 차단이 해제되지는 않습니다. 등록만으로 지식을 반영하거나 출제를 시작하지 않으며 파일 가져오기는 별도 POST로 요청합니다.

### 관리자 지식 가져오기와 이력 조회

`POST /api/v1/knowledge/imports`는 관리자 세션·정확한 Origin·CSRF 또는 아래 전용 Bearer 인증과 JSON `{"manifest_id":"knowledge-r42"}`만 받습니다. 서버가 등록 폴더에서 해당 manifest·metadata를 읽고 전체 검증 뒤 반영합니다. 절대 경로·파일 본문·명령은 요청에 넣지 않습니다. 새 반영은 201/APPLIED, 같은 ID/hash의 재요청은 200/NOOP이며 과거 요청으로 최신 head를 되돌리지 않습니다. `GET /api/v1/knowledge/imports/{import_id}`와 scope GET은 DB만 읽고 가져오기·유료 호출을 시작하지 않습니다. 요청·응답의 정확한 필드는 [상세 설계](design/knowledge-sync.md)를 따릅니다.

같은 scope에 유효한 점유가 있으면 409/IMPORT_IN_PROGRESS입니다. 앱 기동·조회가 점유를 자동 회수하거나 실패 파일을 반복해서 읽지 않습니다. 실패한 신규 export 때문에 차단됐다면 현재 head의 NOOP만으로는 해제되지 않을 수 있습니다. 정상적인 최신 FULL을 게시한 뒤 manifest ID로 명시적으로 재요청합니다. 잘못된 파일을 앱이 수정하거나 원본 Vault에 쓰지는 않습니다.

파일 검사 중 연결·인증 잠금은 반환합니다. 관리자 세션 경로에서는 그 사이 로그아웃·비밀번호 재설정이 발생하면 최종 반영을 거부하며 먼저 commit한 SYNCING 의도는 남습니다. Bearer 경로는 관리자 로그아웃·비밀번호 재설정과 별개이며 토큰을 명시적으로 폐기해야 반영 권한이 사라집니다. DB/schema 장애로 실패 상태를 마무리하지 못했을 때도 성공으로 표시하지 않습니다. 유효한 관리자 세션과 정상 DB를 복구한 뒤 만료된 점유를 재요청으로 회수합니다. 등록·가져오기 UI는 아직 없으며 실제 Vault 데이터와 운영 복구 검증은 별도 범위입니다.

### 출제 자격 조회

`GET /api/v1/knowledge/scopes/{scope_key}/claims/{claim_id}/eligibility?objective=RECALL`은 유효한 관리자 세션만으로 현재 자격을 조회합니다. Origin·CSRF는 필요하지 않으며 Authorization은 기존 지식 조회와 같이 거부합니다. `objective`는 RECALL·UNDERSTAND·COMPARE·APPLY·ANALYZE 중 하나를 한 번만 전달합니다. 입력값을 오류에 포함하지 않습니다.

`eligible`과 순서가 고정된 `reasons`, 판정 DB 시각·head/Claim import ID·내용 hash·검증 revision만 반환합니다. 원문·근거 본문·출처 경로·인증 정보는 반환하지 않습니다. 파일 읽기·import·점유 회수·세션 갱신·퀴즈 생성·유료 호출을 수행하지 않습니다. 조회 직후에도 새 import나 만료로 결과가 바뀔 수 있으며 허용 결과를 장기 캐시하지 않습니다. 정확한 필드·오류·판정 조건은 [출제 게이트 계약](design/knowledge-sync.md#7-현재-출제-게이트)을 따릅니다.

USER_AUTHORED라도 현재 학습 hash·유효한 출처·검증·목표·동기화 상태·차단 조건을 모두 충족해야 허용합니다. USER_APPROVED는 6단계의 앱 승인 기록 도입 전까지 APPROVAL_REQUIRED로 보류합니다. 이 API는 검토용 판정이며 실제 문항 생성/사용 시 모든 핵심 Claim을 다시 검사하는 연결은 4단계에서 구현합니다.

### import 전용 토큰의 로컬 관리

새 이미지를 빌드하고 `0005_import_tokens`까지 migration한 DB에서 실행합니다. 실제 운영 토큰이 필요한 시점에만 발급하며 예제·앱 기동·migration은 토큰을 자동 생성하지 않습니다. 아래 명령의 scope 별칭은 미리 관리자 API로 등록되어 있어야 합니다. 파일은 Git/Docker build에서 제외된 `.local/`의 비공개 폴더에 보존합니다. 웹 앱에 비밀 폴더를 상시 마운트하지 않고 발급용 일회성 컨테이너에만 씁니다.

```bash
install -d -m 700 .local/import-tokens
docker compose run --rm --no-deps \
  --volume "$PWD/.local/import-tokens:/private/import-tokens" \
  app python -m personal_learning_app.import_tokens issue \
  --scope knowledge --output /private/import-tokens/vault.token

docker compose run --rm --no-deps app python -m personal_learning_app.import_tokens list
```

발급 stdout의 `token_id`와 목록의 UUID는 비밀 원문이 아닙니다. 파일에는 비밀 한 줄만 있으며 권한은 `0600`입니다. 부모는 실행 사용자 소유·그룹/다른 사용자 권한 없음이어야 하고 기존 파일·symlink·상대 출력 경로는 거부합니다. 여러 scope가 필요하면 발급 때 `--scope`를 반복합니다. 기존 파일의 내용을 stdout·채팅·로그·명령 인자로 복사하지 않습니다.

폐기는 다음 명령의 `TOKEN_ID`를 발급/목록에서 확인한 UUID로 바꿔 실행합니다. 비밀 파일 없이도 폐기할 수 있으며 파일을 삭제하지 않습니다. 이미 폐기된 ID는 동일하게 유지됩니다.

```bash
docker compose run --rm --no-deps app python -m personal_learning_app.import_tokens revoke TOKEN_ID
```

별도 연동 프로그램은 비공개 파일을 메모리로 읽어 단일 Authorization Bearer 헤더에 사용하고 Cookie·Origin을 보내지 않습니다. 토큰 원문을 프로그램 인자로 넘기지 않습니다. 지원되는 요청은 JSON manifest ID를 보내는 가져오기 POST뿐이며 scope 관리·이력·출제 자격 조회와 관리자 로그인을 허용하는 자격은 아닙니다. 관리자 브라우저 경로는 기존 세션·정확한 Origin·CSRF를 계속 사용합니다.

토큰은 명시적으로 폐기할 때까지 유효하며 자동 갱신·발급이나 관리자 비밀번호 재설정에 따른 암묵적 폐기는 없습니다. 권한 집합을 바꾸거나 파일을 잃었으면 기존 ID를 폐기하고 새 파일 경로로 발급합니다. 발급 실패 시 DB를 rollback하지만 파일은 경로로 자동 삭제하지 않습니다. inode 확인 뒤 교체된 다른 파일이 삭제되는 일을 방지하기 위한 동작입니다. 파일 쓰기 실패·강제 종료·DB commit 응답 유실 때 잔여 파일 또는 미사용 ID가 남을 수 있습니다. CLI의 실패 안내에 따라 파일을 사용하지 말고 목록을 확인해 불필요한 ID를 폐기한 뒤, 운영자가 파일을 확인·정리하고 새 경로로 재발급합니다. 실패한 파일을 덮어써 재사용하지 않습니다.

일반 재시작과 DB 복원은 구분합니다. 복원 시에는 아래 격리 복원 절차의 `prepare-restore`로 복원된 토큰을 모두 폐기하고 scope를 차단한 뒤 필요한 권한만 새 파일로 재발급합니다. 비밀번호 재설정이나 기존 토큰 파일 삭제만으로 이 절차를 대신하지 않습니다. 새 FULL 재동기화까지의 조건은 [복원 계약](design/knowledge-sync.md#63-db-복원-후-보안-초기화와-재동기화)을 따릅니다.

## 3. 중지·재개·업데이트

```bash
docker compose stop
docker compose up -d --wait --wait-timeout 60
```

`stop`은 컨테이너와 데이터를 보존하며 명시적으로 중지한 상태를 유지합니다. `up`은 기존 컨테이너를 재개합니다. Docker 데몬이 다시 시작될 때는 `restart: unless-stopped`가 기존 서비스를 복구하지만, 삭제한 컨테이너를 새로 만들거나 migration을 대신하지 않습니다.

업데이트는 앱을 중지한 뒤 전체 DB 백업을 확보하고 새 코드를 빌드한 다음 DB 준비·migration·앱 시작 순서로 진행합니다. Windows 재부팅 후 자동 시작·접속과 터미널 종료 후 앱 접속 유지는 사용자 수동 검증으로 확인했으며 실제 학습·Vault 연동은 별도 검증이 남아 있습니다.

```bash
(
  set -e
  docker compose stop app
  python3 scripts/manage-db.py backup
  docker compose build app
  docker compose up -d --wait --wait-timeout 60 db
  docker compose run --rm --no-deps app alembic upgrade head
  docker compose up -d --wait --wait-timeout 60 app
)
```

중지·백업·빌드·DB 준비 대기·migration 중 하나라도 실패하면 후속 단계를 실행하지 않습니다. migration 실패 시 자동 downgrade·DB 초기화·볼륨 삭제를 하지 않습니다. DB 스키마가 바뀐 뒤 구버전 이미지만 실행하는 것을 복구 절차로 사용하지 않습니다. 운영 DB를 보존하려면 `docker compose down --volumes`를 실행하지 않습니다.

### 전체 DB 백업

DB가 실행 중일 때 저장소 루트의 일반 WSL 사용자 터미널에서 실행합니다. 호스트에는 Python 3.10 이상과 Docker Compose만 필요하며 PostgreSQL 클라이언트를 따로 설치하지 않습니다.

```bash
python3 scripts/manage-db.py backup
```

기본 대상은 `.env`의 접속 설정을 사용하는 `personal-learning-app` 프로젝트입니다. 도구는 앱 DB 전체를 `pg_dump --format=custom`으로 읽으며 테이블을 선택해서 제외하지 않습니다. 앱을 실행한 상태에서도 DB의 일관된 스냅샷을 얻지만, 업데이트 전에는 위 절차처럼 앱을 먼저 중지해 후속 쓰기를 막습니다. DB까지 중지했다면 먼저 `docker compose up -d --wait --wait-timeout 60 db`로 준비합니다. 백업 실패 시 업데이트를 중단하고 기존 DB를 보존합니다.

성공하면 `.local/backups/<UTC시각>-<무작위값>.dump` 경로를 출력합니다. `.local/`과 백업 디렉터리는 현재 사용자 소유·`0700`, 백업 파일은 `0600`이어야 합니다. 도구는 기존 디렉터리의 권한을 임의 변경하지 않고 맞지 않으면 실패합니다. 덤프 종료·파일 동기화 후 같은 디렉터리에서 완료 파일을 원자적으로 게시하며 기존 백업을 덮어쓰지 않습니다. 실패·Ctrl+C의 임시 파일은 정리하고, 강제 종료로 남은 `.incomplete-*`는 완료 백업으로 사용하지 않습니다.

접속에는 DB 컨테이너의 기존 환경과 로컬 소켓을 사용합니다. DB 비밀번호를 명령행에 넣거나 호스트 포트를 공개하지 않습니다. 백업에는 비밀번호 해시·세션·향후 학습 이력이 함께 포함되며 Git·이미지에서 제외합니다. 성공한 덤프와 실제 복원 성공은 구분하여 주기적으로 아래 격리 복원으로 확인합니다. 자동 주기·보관 기간·별도 저장 장치로의 복사는 아직 구현하지 않았습니다. 같은 디스크의 파일만으로 디스크 손실에 대비할 수는 없습니다.

프로젝트 이름이나 설정 파일을 바꿨다면 백업 시 둘 다 실제 대상에 맞춰 지정합니다. `--project`의 기본값은 `.env`의 `COMPOSE_PROJECT_NAME`으로 자동 변경되지 않습니다.

```bash
python3 scripts/manage-db.py backup --project personal-learning-app-dev --env-file .env.test
```

### 새 프로젝트에 격리 복원

백업 완료 시 출력된 실제 경로로 실행합니다. 다음 파일명은 자리 표시자이므로 보유한 백업 이름으로 바꿉니다.

```bash
python3 scripts/manage-db.py restore .local/backups/실제-백업-파일.dump
```

복원 대상은 매번 새 `pla-restore-<무작위값>` 프로젝트·DB 볼륨입니다. 기존 프로젝트를 대상으로 지정하는 옵션이 없고, 같은 이름의 컨테이너·볼륨이 발견되면 중단합니다. DB만 시작하며 DB 포트·웹 앱은 공개하지 않습니다. 원본 컨테이너·DB·볼륨은 변경하지 않습니다. 백업은 현재 사용자 소유의 `0600` 일반 파일이어야 하며 심볼릭 링크·다른 형식은 거부합니다.

`pg_restore --single-transaction`으로 전체 스키마·데이터·시퀀스·제약을 복원하고 중간 실패 시 되돌립니다. 소유권·GRANT/REVOKE는 복사하지 않고 새 DB에 초기화한 앱 전용 role을 소유자로 사용합니다. 서버 공통 role·DB 비밀번호·`.env`·Vault 원본·이미지는 DB 백업의 대상이 아닙니다. 별도 ACL이나 확장을 도입하면 이 절차의 호환성도 다시 검증해야 합니다. 형식·옵션의 의미는 [PostgreSQL 18 pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html)와 [pg_restore](https://www.postgresql.org/docs/18/app-pgrestore.html)를 따릅니다.

복원 완료 시 도구가 해당 프로젝트 이름을 포함한 후속 명령을 출력합니다. 일반 사용자 터미널에서 **출력된 명령을 순서대로** 실행합니다.

1. 호환되는 현재 코드의 앱 이미지를 빌드합니다.
2. 해당 격리 DB에 `alembic upgrade head`를 실행합니다. 백업보다 코드가 오래됐거나 migration이 실패하면 중단하고 호환되는 코드를 준비합니다. 자동 downgrade·강제 revision 변경은 하지 않습니다.
3. **출력된 격리 프로젝트의** `run --rm --no-deps app python -m personal_learning_app.recovery prepare-restore`를 대화형으로 실행합니다. 웹 앱·작업 실행기가 중지된 복원 대상인지 확인한 뒤 `RESTORE`를 입력합니다. 같은 트랜잭션에서 유효 import 토큰을 모두 폐기하고 모든 scope를 `BLOCKED`·`requires_new_revision=true`·`RESTORE_REQUIRED`로 표시하며 진행 중 import의 점유/이전 상태를 초기화합니다. 이미 폐기된 시각·head·불변 지식·등록 경로/version·enabled·관리자/세션·학습 이력은 보존합니다. 등록이나 관리자가 없는 DB도 같은 명령을 실행할 수 있습니다. 전역 복구 epoch와 `recovery_required=true`·`projection_rebuild_required=true`를 기록하고 미완료 생성 작업을 `BLOCKED_BY_RECOVERY`로 보류합니다. 원래 작업 상태·입력 snapshot·다음 실행 시각은 보존하고 실행 token/lease·이전 재개 승인을 지웁니다. 이미 보류 중이면 같은 epoch를 유지하고 완료/최종 실패 작업은 바꾸지 않습니다. 성공 출력의 생성 작업 수는 이번 실행에서 새로 보류한 개수입니다.
4. 같은 격리 프로젝트의 `run --rm --no-deps app python -m personal_learning_app.admin reset-password`를 대화형으로 실행합니다. `RESET` 확인과 새 비밀번호 숨김 입력을 마치면 복원된 모든 세션이 삭제됩니다. 관리자가 없던 백업만 `init`으로 초기 설정합니다.

`run`은 서비스 포트를 게시하지 않으며 웹 서버를 시작하지 않습니다. 비밀번호나 확인 문구를 인자·파이프·환경변수로 전달하거나 `-T`를 추가하지 않습니다. 백업 시점의 과거 세션과 토큰이 다시 유효해질 수 있으므로 복원 준비와 재설정 전에는 웹 앱을 시작하지 않습니다. 단계 하나라도 실패하면 후속 단계를 멈추고 앱을 시작하지 않습니다. 복원 준비는 실패 시 전체 rollback하며, commit 응답 유실 등으로 결과가 불확실하면 다시 실행합니다. 이미 폐기한 토큰의 시각은 바뀌지 않습니다. 이 도구는 운영 DB 교체나 격리 데이터를 운영으로 합치는 기능을 제공하지 않습니다.

필요한 import 토큰은 위 로컬 관리 명령에 **같은 격리 프로젝트 접두사**와 비공개 폴더 mount를 적용해 새 파일로 발급하고, 이전 토큰 파일을 다시 사용하지 않습니다. 복원 준비 명령은 파일을 읽거나 토큰을 자동 재발급하지 않습니다. Vault/adapter에서 현재 전체 상태를 복원 head와 이미 게시된 revision보다 높은 새 revision의 FULL로 내보냈는지 먼저 확인합니다. 각 scope는 해당 FULL의 명시적 import 성공으로만 scope 차단이 해제됩니다. 학습 전역 보류와 생성 작업 보류는 FULL로 해제되지 않습니다. 과거/동일 head의 NOOP·재활성화·앱 재시작·비밀번호 재설정은 차단을 해제하지 않으며 최신 export가 없거나 import가 실패한 scope는 계속 차단됩니다. CLI가 실제 Vault의 최신성이나 웹 앱 중지 여부를 자동 판별하지 않으므로 운영자가 확인합니다.

`manage-db.py restore` 실패·취소 시 생성한 격리 프로젝트 이름을 먼저 출력하고 해당 DB를 중지합니다. 실패한 격리 볼륨은 조사할 수 있도록 남기며 원본·백업은 지우지 않습니다. 오류 원문에는 개인 SQL이 들어갈 수 있어 도구가 그대로 출력하지 않습니다. 설정 파일·Docker/DB 상태·파일 권한/형식·디스크 공간을 확인합니다.

검증이 끝난 격리 DB만 삭제하려면 도구가 출력한 마지막 `down --volumes --remove-orphans` 명령을 사용합니다. 삭제 대상의 `-p`가 출력된 `pla-restore-...`인지 확인합니다. 운영 프로젝트의 볼륨 삭제 명령으로 바꿔 실행하지 않습니다.

### 학습 작업 복구의 현재 범위와 후속 설계

현재 `prepare-restore`는 토큰 폐기·scope 차단과 함께 전역 보류·미완료 생성 작업 보류를 수행합니다. 전역 보류 중 내부 생성 등록은 `RECOVERY_REQUIRED`로 거부되며 조회·인증 관리·새 FULL 가져오기는 가능합니다. 재시작·비밀번호 재설정·새 FULL은 전역 보류를 해제하지 않습니다. 생성 실행기·채점/replay 작업과 `resume-jobs` 명령은 아직 구현되지 않았으므로 현재는 학습 작업을 재개할 수 없습니다. DB에서 보류 플래그를 수동으로 지우는 절차는 제공하지 않습니다. 다음은 [퀴즈·학습 루프의 복원 계약](design/quiz-and-learning.md#93-복원과-재현-불가)에 따라 확장할 설계이며 현재 사용할 명령 안내가 아닙니다.

채점/replay 작업 도입 시에도 복원 준비가 미완료 작업을 `BLOCKED_BY_RECOVERY`로 보류하고 기존 입력·상태·시도 횟수를 보존하며 실행 token/lease를 무효화합니다. 관리·조회·새 FULL 가져오기는 허용하되 전역 보류가 풀리기 전에는 새 학습과 작업 실행을 막습니다. 이어 같은 격리 프로젝트의 로컬 recovery CLI에서 `resume-jobs --dry-run`으로 계획을 조회하고 대화형 `resume-jobs`로 재검사·승인합니다. 조건을 충족하지 못한 개별 작업은 보류를 유지합니다.

과거 생성은 종료하고 당일 생성은 승인 후에도 오늘 화면 POST를 기다립니다. 미완료 채점은 유효한 입력·남은 시도 조건을 확인한 뒤 재개하며, 최신 target의 replay가 복원된 학습 상태를 재검증합니다. 완료·최종 미채점·미확정 과금 작업은 자동으로 다시 실행하지 않습니다. 실제 명령·오류·권한·격리 복원 검증 결과는 기능 구현 시 이 문서에 갱신합니다.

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
- 지식 export의 엄격한 JSON·필드/참조·원문/Claim hash·검증 상태·UTC·상한, symlink/특수 파일 거부·파일/부모 경로 교체·짧은 읽기·파일 증가·descriptor 정리
- 지식 migration·metadata 일치와 기존 인증 보존, DB 내부 scope 등록·설정 변경, FULL·빈 FULL·중복·역순·충돌·소유권 경쟁·불변 이력·전체 rollback·점유 회수와 늦은 결과 거부
- scope 관리 HTTP의 세션·Origin/CSRF·Bearer 거부·입력/응답 경계, 설정 버전 경쟁·로그아웃/재설정과 변경의 순서·중간 만료/DB 실패 rollback
- 가져오기 HTTP의 APPLIED/NOOP·이력 조회·파일 오류·충돌, 파일 검사 중 DB 연결 반환·인증/설정 변경·점유 회수·늦은 결과 거부·실패 기록 불가와 schema 재검사
- 실제 PostgreSQL의 미적용 스키마 차단·baseline 멱등성·advisory lock·제한된 앱 role·연결 풀 복구
- 관리자 초기 설정 경쟁·migration 반복 시 기존 해시 보존·재설정 행 잠금·전체 세션 삭제·삭제 실패 시 전체 rollback·업무 데이터 보존·인증 스키마 제약
- 실제 의사 터미널(PTY)의 숨김 입력·초기 설정·재설정, 파이프 입력 거부·미적용 스키마에서 입력 전 실패
- 인증 API의 쿠키·해시·7일 고정 만료·세션 교체·Origin/CSRF·요청 크기 제한·로그인 시도 제한·재설정/로그아웃 동시성·비밀값 비노출
- 실제 Chromium의 로그인 실패·성공·새로고침·같은 쿠키로 재접속·로그아웃·다른 Origin 차단·장애 복구·재설정 후 재인증·화면 만료 타이머
- HTTP 앱 기동·liveness/readiness·미구현 API와 asset의 404·비루트 사용자·export 쓰기 차단
- DB 중단 시 readiness 503·liveness 200, 재기동 후 앱을 재시작하지 않는 연결 복구
- 실제 app·db 컨테이너 재생성 후 업무용 가짜 데이터·관리자 해시·세션/만료 시각·로그인 시도 제한 유지
- 전체 custom dump·새 프로젝트 복원, 실제 TTY 비밀번호 재설정으로 복원 세션만 무효화, 원본 DB 보존
- 잘린 백업의 복원 실패·전체 트랜잭션 rollback·격리 DB 중지와 원본 접근 유지

성공·실패와 관계없이 스크립트가 만든 프로젝트의 컨테이너·네트워크·볼륨만 정리합니다. 복원 검증이 만든 격리 프로젝트와 가짜 백업도 정리하고 기존 백업은 보존합니다. 빌드 이미지와 로컬 `.env.test`는 남깁니다. 통합 테스트는 해당 격리 DB의 `public` 스키마를 초기화하므로 개인 데이터를 담은 DB에 직접 실행하지 않습니다. 실제 Vault·LLM 키·유료 호출은 사용하지 않습니다.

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

2026-11-29 백업·격리 복원 도구를 추가한 코드에서 전체 스크립트를 끝까지 통과했습니다. 단위 테스트 84개·통합 테스트 44개와 Python 정적/형식 검사·프론트엔드 빌드 확인(변경 없는 입력의 빌드 캐시 재사용), HTTP/DB 복구를 포함합니다. 단위 테스트는 불완전 파일 정리·권한/심볼릭 링크 거부·대상 충돌 차단·실패 시 격리 DB 중지·오류 원문 비노출을 확인했습니다. 별도 운영 검증에서는 실제 app·db 컨테이너를 재생성한 뒤 업무용 가짜 JSON/바이너리·시퀀스·관리자 비밀번호·세션/고정 만료 시각·로그인 시도 제한 유지를 확인했습니다. 전체 custom dump를 새 프로젝트에 복원하고 migration·실제 TTY 재설정 후 복원 세션이 전부 삭제되는 동안 원본 세션·데이터는 유지됐습니다. 백업 끝부분을 자른 복원은 실패하고 전체 테이블 생성을 되돌렸으며 격리 DB가 중지됐습니다. 이 검증이 만든 컨테이너·네트워크·볼륨·가짜 백업은 정리했습니다.

### Windows 브라우저·WSL 종료/재시작 실사용 검증

2026-11-29 기준 코드 `07d69d0`으로 운영용 `.env`를 새로 생성하고 runtime 이미지를 빌드했습니다. 전용 DB 준비·명시적 migration·앱 기동 순서를 실행했으며 스키마는 `0003_login_limits`, app·db 모두 healthy였습니다. 앱은 비루트로 실행하고 `127.0.0.1:18080`만 공개하며 DB 포트는 공개하지 않았습니다. 기존 systemd·Docker 자동 시작 설정을 확인했으며 호스트 설정·방화벽·시작 작업은 변경하지 않았습니다.

WSL과 Windows PowerShell에서 `/`, `/health/live`, `/health/ready`, `/api/v1/auth/session`의 HTTP 200을 확인했습니다. 관리자는 사용자가 로컬 CLI의 숨김 입력으로 설정했고, 실제 Windows 브라우저에서 로그인·새로고침 후 로그인 유지까지 확인했습니다. 비밀번호를 채팅·파일·명령행으로 전달하지 않았습니다.

운영 DB 전체 백업을 확보한 뒤 Windows 측 별도 프로세스에서 `wsl.exe --shutdown`과 Ubuntu-22.04 재기동을 실행했습니다. 재기동 후 `docker compose up`이나 migration을 다시 실행하지 않고 Docker와 app·db가 복구된 상태를 확인했습니다. 커널 boot ID는 바뀌었고 컨테이너 ID는 동일했으며 관리자 자격 버전·세션 생성/만료·로그인 시도 제한·migration 상태가 종료 전과 일치했습니다. 종료·배포판 실행 명령은 [Microsoft WSL 명령 문서](https://learn.microsoft.com/en-us/windows/wsl/basic-commands)를 기준으로 합니다.

중간 자동 검증 프로세스의 Windows HTTP 재시도는 제한 시간 안에 성공하지 못했습니다. 그 기록을 성공으로 바꾸지 않았으며 원인은 확정하지 못했습니다. 이후 별도의 Windows PowerShell에서 `localhost`와 `127.0.0.1` 양쪽의 `/`, `/health/live`, `/health/ready`가 모두 200이었고, 사용자가 기존 브라우저 탭을 새로고침하여 비밀번호 재입력 없이 로그인 유지를 확인했습니다. 이 결과를 재시작 직후 접근 지연이 없다는 보장으로 해석하지 않습니다.

검증 중 재기동용 Windows 프로세스가 최대 600초의 Linux 대기 프로세스를 유지했으므로, 이 자동 검증만으로 모든 터미널을 닫은 뒤 WSL 자체가 계속 실행된다고 판단하지 않았습니다. systemd 서비스만으로 WSL 실행 유지를 보장하지 않는다는 [Microsoft의 안내](https://learn.microsoft.com/en-us/windows/wsl/systemd/)도 구분합니다. Windows 자체는 재부팅하지 않았으며 기존 Windows의 WSL 자동 시작 작업도 이번에 확인하지 않았습니다.

이 Windows·WSL 실사용 검증에서는 앱 소스·스키마를 바꾸지 않았으며 전체 자동 테스트를 추가로 실행하지 않았습니다. 이 실사용 검증 당시에는 Windows 재부팅 후 자동 시작·터미널 종료 후 유지·실제 Vault 연동과 학습 기능 검증이 남아 있었습니다.

이후 비밀번호 최소 길이를 11자로 조정하고 전체 기반 검증을 다시 실행해 단위 테스트 84개·통합 테스트 44개, 프론트엔드 타입·린트·빌드와 DB 백업·격리 복원을 통과했습니다. 10자 입력 거부와 11자 비밀번호의 실제 TTY 초기 설정·재설정·Chromium 로그인을 확인했습니다. 최대 128자·UTF-8 1024 bytes·해시 방식은 유지했습니다. 운영 DB 백업 후 앱 컨테이너만 갱신했으며 관리자·세션·시도 제한 상태 보존과 실제 제공되는 서버·프론트엔드의 11자 정책 적용을 확인했습니다.

### Windows 재부팅·터미널 종료 후 사용자 확인

2026-11-29 사용자가 Windows 재부팅 후 자동 시작·접속과 터미널 종료 후 앱 접속 유지를 확인했습니다. 이는 사용자 수동 검증 결과이며, 자동 시작 작업의 상세 설정·부팅 로그를 직접 수집하거나 Windows 재부팅을 자동 실행한 결과로 기록하지 않습니다. 앞선 자동 HTTP 확인의 시간 초과와 원인 미확정 기록은 유지합니다.

이 확인까지 포함해 2단계 실행 기반·인증 검증을 완료합니다. 실제 학습 기능·Vault 연동은 미구현이며, 전체 기능을 구현한 뒤 7단계에서 재부팅·장애·데이터 보존을 다시 검증합니다. 이번 갱신은 문서 상태 반영만 수행하며 앱 코드·호스트 설정을 변경하거나 전체 테스트를 다시 실행하지 않았습니다.

### 지식 export 파서·파일 경계 검증

2026-11-29 지식 가져오기의 첫 구현으로 `knowledge.py`의 스냅샷 파서와 `knowledge_files.py`의 읽기 전용 파일 검증을 추가했습니다. [상세 설계](design/knowledge-sync.md)의 공유 가능한 가상 JSON을 테스트 이미지에만 복사하고, 변형한 입력과 임시 폴더로 오류·경계 조건을 검증했습니다. 새 의존성·DB 스키마·API·운영 CLI를 추가하지 않았습니다.

최종 실행 코드에서 `bash scripts/check-runtime.sh`가 끝까지 통과했습니다. 단위 테스트 **254개**(새 파서·파일 테스트 170개 포함)와 통합 테스트 **44개**(Chromium 4개 포함), Python 정적/형식 검사·프론트엔드 빌드 확인을 포함합니다. 변경 없는 프론트엔드와 운영 의존성 설치 단계는 잠금·digest를 유지한 빌드 캐시를 재사용했습니다. 격리 PostgreSQL·HTTP 경계·DB 중단/복구·컨테이너 재생성 데이터 보존·전체 백업과 격리 복원·잘린 백업 rollback도 통과했고, 해당 실행의 컨테이너·네트워크·볼륨을 정리했습니다.

공백뿐인 근거·참조 거부는 일반 공백·탭/줄바꿈·Unicode 공백에 대해 24개 조합으로 확인했습니다. 본문이 있는 근거의 공백을 원문대로 보존하는 사례까지 25개 회귀 테스트를 위 수치에 포함합니다.

파일 검증은 원문/Claim hash와 스냅샷 내부 무결성 확인이며 실제 기술 사실 검증이나 출제 승인 기능이 아닙니다. scope 등록·import 이력 저장·DB 트랜잭션·import 인증/API·출제 게이트와 지식/실행자 토큰의 복원 준비 기능은 아직 미구현입니다. 이번 실행은 현재 인증 전용 복원 절차를 재검증한 것으로, 후속 지식·토큰 복구 계약까지 통과한 결과로 표현하지 않습니다. 실제 Vault·LLM·운영 DB·Windows 실사용 검증이나 운영 앱 업데이트는 수행하지 않았습니다.

### 지식 DB·원자적 반영 검증

2026-11-29 `0004_knowledge_storage` migration과 지식 모델·내부 등록/반영 함수를 구현했습니다. scope 등록·설정 변경과 파일 검증 후 스냅샷 저장에 필요한 내부 기능이며 관리자 API·import 인증/API·출제 게이트는 아직 연결하지 않았습니다. 현재 운영 앱에서 지식을 가져오는 명령·화면은 제공하지 않습니다.

최종 실행 코드에서 `bash scripts/check-runtime.sh`가 끝까지 통과했습니다. 단위 테스트 **254개**, PostgreSQL 통합 테스트 **89개**(새 영속화 테스트 45개 포함), Python 정적/형식 검사·프론트엔드 빌드 확인과 HTTP/DB 중단·복구를 포함합니다. 변경 없는 프론트엔드·운영 의존성 단계는 잠금·digest를 유지한 빌드 캐시를 재사용했습니다. 컨테이너 재생성의 데이터·세션·시도 제한 유지, 전체 custom dump·격리 복원·TTY 비밀번호 재설정과 잘린 백업 rollback도 통과했습니다. 해당 실행의 테스트 컨테이너·네트워크·볼륨·가짜 백업은 정리했습니다.

새 PostgreSQL 테스트는 migration과 전체 metadata의 일치·기존 인증 데이터 보존, 전체/빈 FULL·중복·역순·같은 ID/hash 및 revision 충돌, Vault별 identity·scope 소유권 경쟁/이동, 불변 출처·검증·차단 보존을 확인했습니다. 불변 이력 7개 테이블의 수정/삭제 거부, 같은 FULL 밖 출처 FK 거부, SAVEPOINT 내부 DB 실패의 전체 rollback, 파일 검사 중 DB 연결 미사용, 점유 만료·회수·늦은 결과·설정 변경과 캐시된 ORM 상태의 재확인도 포함합니다.

이 실행의 백업·복원은 새 스키마와 기존 인증·가짜 업무 데이터의 복원을 확인한 것입니다. 지식 스냅샷 행을 담은 복원과 실행자 토큰 폐기·전체 scope 차단·최신 FULL 재동기화 준비 기능은 아직 검증하지 않았습니다. 3단계의 복원 준비 계약은 해당 기능 구현과 함께 확장해야 하며, 비밀번호 재설정만으로 지식의 최신성을 보장하지 않습니다. 실제 Vault·LLM·Windows 실사용 검증과 운영 앱 업데이트·운영 DB migration은 수행하지 않았습니다.

### scope 관리 API 검증

2026-11-29 scope 관리 GET/POST/PATCH를 기존 관리자 세션·Origin·CSRF와 연결했습니다. 기존 로그아웃의 인증 검증을 공통 함수로 분리하되 세션 배타 잠금을 유지하고 scope 변경은 공유 잠금을 commit까지 유지합니다. 공유 JSON 읽기에서 중복 키를 거부하며 scope API도 스트리밍 4 KiB 상한과 입력값 없는 오류 응답을 적용합니다. 새 migration·의존성·등록 UI·가져오기 API는 추가하지 않았습니다.

집중 검증에서 새 API와 기존 인증·동시성·입력 테스트 101개가 통과했습니다. 이후 현재 head 응답·잘못된 경로 변경의 보존 검증을 추가했습니다. 첫 전체 실행은 단위 테스트 256개·정적/형식 검사를 통과한 뒤 통합 테스트 중 종료 신호 143으로 중단됐습니다. 그 시점까지 개별 테스트 실패 보고는 없었지만 중단 원인은 확정하지 못했고, 그 실행의 테스트 프로젝트·볼륨은 정리됐습니다. 이를 전체 성공으로 기록하지 않습니다.

최종 실행 코드를 바꾸지 않고 `bash scripts/check-runtime.sh`를 로그를 남기는 별도 프로세스에서 다시 실행해 종료 코드 **0**으로 끝까지 완료했습니다. 단위 테스트 **256개**, PostgreSQL 통합 테스트 **150개**(새 scope HTTP 테스트 61개 포함), Python 정적/형식 검사·프론트엔드 빌드 확인, HTTP 경계·DB 중단/복구·컨테이너 재생성 보존·전체 백업/격리 복원·실제 TTY 재설정·잘린 백업 rollback이 통과했습니다. 프론트엔드·잠금 의존성 입력은 변경하지 않아 해당 빌드 단계를 캐시로 재사용했습니다. 재실행의 컨테이너·네트워크·볼륨·가짜 백업도 정리했습니다.

새 HTTP 테스트는 미인증/만료/자격 버전 불일치/로그아웃/재설정 뒤 접근 거부, Bearer·Cookie 혼용 거부, 정확한 Origin/CSRF, 엄격한 타입·중복 키·크기·경로 제한과 비밀값 비노출을 확인했습니다. 조회의 세션/점유 무변경·정렬·현재 head 응답·설정 변경의 점유 취소, 같은 버전의 동시 변경·동시 등록, 변경이 먼저 잠금을 얻은 경우 무효화의 대기와 무효화가 먼저인 경우 변경 거부도 실제 PostgreSQL에서 확인했습니다. 저장 중 만료·DB 실패는 새 등록과 Vault 생성까지 전부 rollback했습니다.

실제 Vault·LLM·Windows 실사용 검증과 운영 앱 업데이트·운영 DB migration은 수행하지 않았습니다. import 인증/API·출제 게이트·실행자 토큰과 복원 준비 기능, 지식 행을 담은 복원은 후속 범위입니다. scope 관리 API만으로 3단계 전체나 실제 Vault 연동을 완료한 것으로 표시하지 않습니다.

### 관리자 지식 가져오기 API 검증

2026-11-29 관리자 세션 기반 POST 가져오기와 GET 이력 조회를 연결했습니다. 등록된 export의 manifest ID만 받아 점유를 먼저 commit하고, DB 연결·인증 잠금을 반환한 채 파일을 검증한 뒤 별도 트랜잭션에서 DB/schema·인증·점유를 재검사합니다. 최종 commit 직전에는 인증 검사 뒤 DB 시각으로 점유 만료도 확인합니다. 이력 조회는 DB만 읽습니다. scope API의 기존 URL·보호 경계를 유지하고 응답의 head 요약과 관리자 로그인·오류 확인의 테스트 준비를 재사용합니다. 새 migration·의존성·유료 호출은 추가하지 않았습니다.

새 가져오기 HTTP 테스트 54개와 기존 scope 테스트의 집중 검증 **115개**가 통과했습니다. 최종 실행 코드의 `bash scripts/check-runtime.sh`는 통합 테스트 도중 종료 신호 143으로 한 차례 중단됐으며 원인은 확정하지 못했습니다. 코드를 바꾸지 않고 로그·종료 코드를 보존하는 별도 프로세스로 재실행해 종료 코드 **0**으로 완료했습니다. 단위 테스트 **256개**, PostgreSQL 통합 테스트 **204개**, Python 정적/형식 검사·프론트엔드 빌드 확인과 HTTP/DB 중단·복구를 포함합니다. 변경 없는 프론트엔드·잠금 의존성 입력의 빌드 단계는 캐시를 재사용했습니다. 컨테이너 재생성 보존·전체 백업/격리 복원·실제 TTY 재설정·잘린 백업 rollback도 통과했으며 해당 테스트 프로젝트·볼륨·가짜 백업을 정리했습니다.

실제 파일과 PostgreSQL에서 APPLIED/NOOP·빈 FULL·과거 이력 조회·manifest/revision/검증/소유권 충돌을 확인했습니다. 파일 누락·hash·JSON·schema·scope·symlink·크기 오류는 기존 head·지식 이력을 보존했습니다. 파일 검사 중 연결을 보유하지 않는 점과 로그아웃·재설정·만료·설정 변경·점유 교체 뒤의 반영 거부를 검증했습니다. 최종 인증 중 점유가 만료되면 신규 반영·NOOP 모두 409/IMPORT_REPLACED로 전체 rollback하고 기존 head·이력을 보존하는 점을 확인했습니다. 늦은 성공·실패가 새 성공 상태를 덮어쓰지 않는 점, 중간 DB 실패의 전체 rollback, 실패 기록 불가 시 SYNCING 유지와 안전한 503, 파일 검사 뒤 schema 재검사도 포함합니다. 응답·오류 로그에서 토큰·원문·파일 경로·SQL 예외 원문이 노출되지 않는 것을 확인했습니다.

운영 앱 업데이트·운영 DB migration·실제 Vault/LLM·Windows 실사용 검증은 수행하지 않았습니다. 관리 UI·전용 토큰·출제 게이트·복원 준비 기능과 지식 스냅샷 행을 담은 복원은 아직 구현·검증하지 않았습니다. 이번 백업/복원은 기존 인증·가짜 업무 데이터 경로의 재검증이며 실제 지식·토큰 복원 계약 전체를 통과한 결과로 표시하지 않습니다.

### 현재 지식의 출제 게이트 검증

2026-11-29 현재 FULL·학습목표·학습 선언과 내용 hash·출처·검증 revision/근거·유효 기간·현재/보존 차단을 확인하는 게이트와 관리자 자격 조회 API를 구현했습니다. 단일 SQL 문으로 DB 시각과 관련 상태를 읽으며 조회만으로 파일·import·job·유료 호출·학습 승인·세션 갱신을 수행하지 않습니다. 기존 파일 게시 테스트 준비를 가져오기 테스트와 공유하고 새 migration·의존성은 추가하지 않았습니다.

최종 실행 코드의 `bash scripts/check-runtime.sh`는 종료 코드 **0**으로 완료했습니다. Ruff/형식 검사, 단위 테스트 **256개**, PostgreSQL 통합 테스트 **243개**, HTTP·읽기 전용 export·DB 중단/복구·컨테이너 재생성 보존과 전체 백업/격리 복원·실제 TTY 재설정·잘린 백업 rollback을 통과했습니다. 변경 없는 프론트엔드·잠금 입력의 빌드 단계는 캐시를 재사용했으며 테스트 프로젝트·컨테이너·볼륨은 정리했습니다.

새 게이트 테스트 **39개**는 허용/불허 조건·복수 사유 순서·만료 직전/동일/이후 경계·인증/입력·민감 정보 비노출·조회 무변경을 검증합니다. 내용 변경 후 이전 학습 선언의 불허, 최신 검증 철회·보존된 차단·현재 FULL 누락·과거 NOOP·scope 이동·다른 Vault·동기화 중/실패·재활성화 뒤의 판정을 확인했습니다. 판정 SQL 직후 다른 import를 commit해도 응답이 서로 다른 FULL의 정보를 섞지 않는 것을 확인했습니다.

실제 Vault/LLM·Windows 실사용 검증과 운영 앱 업데이트·운영 DB migration은 수행하지 않았습니다. 조회 결과는 현재 snapshot의 진단이며 실제 문항 생성/사용 시 재검사 연결은 4단계, USER_APPROVED의 앱 학습 승인은 6단계 범위입니다. 실행자 토큰·복원 준비 기능과 지식/토큰을 담은 전체 복원 검증도 후속 범위입니다.

### import 전용 토큰 인증 검증

2026-11-30 `0005_import_tokens`로 토큰 UUID·digest·생성/폐기 시각과 scope 권한을 추가했습니다. 로컬 발급/목록/폐기와 가져오기 POST의 Bearer 인증을 연결하고 기존 관리자 세션·Origin/CSRF를 유지했습니다. 32 random bytes의 비밀은 비공개 0600 파일에 한 번만 쓰며 stdout·오류·목록·DB에는 원문을 넣지 않습니다. scope 관리·이력·자격 조회는 Bearer를 거부하고 관리자 비밀번호 재설정은 토큰을 암묵적으로 폐기하지 않습니다.

최종 코드의 `bash scripts/check-runtime.sh`는 종료 코드 **0**으로 완료했습니다. Ruff/형식 검사, 단위 **256개**, PostgreSQL 통합 **298개**와 HTTP·읽기 전용 export·DB 중단/복구·컨테이너 재생성 보존·전체 백업/격리 복원·실제 TTY 재설정·잘린 백업 rollback을 통과했습니다. 변경 없는 프론트엔드·잠금 입력의 빌드 단계는 캐시를 재사용했고 테스트 프로젝트·컨테이너·볼륨은 정리했습니다.

새 토큰 테스트 **55개**는 APPLIED/NOOP·권한·잘못된 토큰·Cookie/Origin 혼용·관리/조회 접근 제한·파일 검사 중 연결 반환·폐기/반영의 양방향 잠금 순서·commit 직전 재검사를 확인합니다. 발급 파일의 권한·기존 파일/symlink 거부·오류 시 파일 보존·교체 파일 삭제 방지·DB 실패 rollback과 제약·CLI 비밀값 비노출·관리자 미설정/미준비 schema 거부·기존 지식/인증 migration 보존도 포함합니다. 초기 집중 검증 98개는 통과했으며 보강한 경쟁 테스트에서 잠금 대기를 관측하지 못한 실패가 한 차례 있었습니다. 관측을 기존 인증 테스트처럼 AUTOCOMMIT으로 분리한 뒤 실제 잠금 대기를 확인했고 경계 9개를 통과했습니다. 이후 inode 확인 직후 교체된 파일이 삭제되는 회귀를 수정 전 재현했습니다. 경로 자동 삭제를 제거하고 파일 보존·CLI 복구 안내와 관리자 세션/Bearer의 재설정 차이를 검증한 회귀 6개 및 최종 전체 검증을 통과했습니다.

실제 운영 토큰 발급·운영 DB migration·운영 앱 배포와 실제 Vault/LLM·Windows 실사용 검증은 수행하지 않았습니다. 전체 백업/복원 검증은 기존 인증·가짜 업무 데이터 경로의 재검증입니다. 복원된 토큰 전체 폐기·지식 scope 차단·최신 FULL 강제와 지식/토큰 데이터가 있는 운영 복원 검증은 후속 작업이며 현재 복구 절차가 완료됐다고 표시하지 않습니다.

### 지식·토큰 복원 준비 검증

2026-11-30 `personal_learning_app.recovery prepare-restore`와 복원 후 안내를 구현했습니다. 기존 `0005_import_tokens` 스키마를 재사용하며 새 의존성·migration은 추가하지 않았습니다. 일반 사용자의 대화형 `RESTORE` 확인 뒤 유효 토큰 전체 폐기·모든 scope 차단·진행 중 점유 초기화를 한 트랜잭션으로 처리합니다. 기존 폐기 시각·head·버전·출처/검증·scope 설정·관리자/세션을 보존하며, 비밀번호 재설정과 필요한 권한 재발급은 별도 순서로 수행합니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 **0**으로 완료했습니다. Ruff/형식과 호스트 Python 3.10 호환 검사, 단위 **268개**, PostgreSQL 통합 **310개**, HTTP·읽기 전용 export·DB 중단/복구·컨테이너 재생성 보존·전체 DB 백업/격리 복원·잘린 백업 rollback이 통과했습니다. 변경 없는 프론트엔드·의존성 입력은 빌드 캐시를 재사용했습니다. 새 단위 12개·통합 12개는 TTY/인자/실패 경계·명령 순서, 모든 동기화 상태와 비활성 등록의 차단, 원자성·재실행·기존 데이터 보존, 이전 점유·파일 읽기 중 복구·최종 commit 경쟁, 새 권한/새 FULL로만 회복되는 조건을 확인합니다. 기존 관리자 CLI와 묶은 집중 검증은 단위 **27개**·통합 **15개**를 통과했습니다.

격리 복원에서는 가짜 r42 지식·유효/폐기 토큰을 실제 custom dump로 백업했습니다. 이후 원본 테스트 DB에 r43 검증 철회와 토큰 폐기를 반영하고, 과거 백업을 별도 DB에 복원해 과거 토큰과 READY가 되살아나는 상황을 확인했습니다. 서비스 포트를 열지 않은 복원 대상에서 실제 TTY 복구 준비를 두 번 실행해 전체 토큰 폐기·모든 scope 차단·이력 보존을 확인했습니다. 실제 TTY 비밀번호 재설정 뒤 새 토큰으로 같은 head의 NOOP를 요청해도 차단을 유지했고, 최신 철회를 담은 r44 FULL로 해당 scope만 READY가 된 뒤에도 철회 Claim은 계속 출제 불가였습니다. 원본 테스트 DB의 r43·폐기 토큰·세션·업무 데이터는 그대로였으며 해당 테스트 프로젝트·볼륨·가짜 백업은 정리했습니다.

첫 집중 실행은 빌드 도중 종료 신호 143으로 중단됐고 원인은 확정하지 못했습니다. 별도 프로세스에서 로그·종료 코드를 보존해 재실행했으며, 검증 중 테스트의 문자열 학습목표를 Enum처럼 사용한 오류와 호스트 스크립트의 형식 대상 버전 설정을 수정했습니다. 최종 실행 코드의 전체 검증은 위와 같이 통과했습니다.

이는 fixture 기반 앱 복원 검증입니다. 실제 Vault 최신성·운영 데이터 복원/교체·운영 토큰 발급/앱 배포·LLM·Windows 수동 검증은 수행하지 않았습니다. 실제 Vault와 전체 학습/정정 이력을 포함한 운영 검증은 7단계에 남깁니다. 복원 준비 명령은 웹 앱 중지나 실제 export 최신성을 자동 판별하지 않으며 운영자가 절차에 따라 확인해야 합니다.

### 학습 단위·Recipe 저장과 복원 검증

2026-12-02 `0006_learning_identities`에서 Learning Unit·Recipe의 identity 테이블과 제약을 추가했습니다. 새 코드를 배포할 때는 기존 절차대로 백업한 뒤 명시적으로 migration해야 합니다. migration·앱 기동·GET·지식 import는 학습 identity를 자동 등록하지 않습니다. 등록·조회는 후속 생성 서비스가 사용할 내부 함수이며 퀴즈 API·학습 상태 저장 기능의 공개를 뜻하지 않습니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 **0**으로 완료했습니다. 단위 **474개**·PostgreSQL 통합 **338개**, 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP/DB 복구·컨테이너 재생성·전체 백업/격리 복원·실제 TTY 복구 준비/재설정·잘린 백업 rollback을 통과했습니다. 가짜 단위·Recipe 행을 담은 custom dump를 별도 DB에 복원해 같은 ID가 유지되는지 확인했으며 복구 준비가 이 행을 변경하지 않는 것도 검사했습니다. 테스트 프로젝트·볼륨은 정리했습니다. 운영 앱/DB migration·운영 데이터 복원·실제 Vault/LLM·Windows 수동 검증은 수행하지 않았습니다.

2026-12-03 세션·생성 작업 저장과 복원 보류를 추가한 최종 전체 기반 검증을 종료 코드 0으로 완료했습니다. 단위 테스트 493개·PostgreSQL 통합 398개와 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP/DB 복구·컨테이너 재생성·전체 백업/격리 복원·TTY 준비/재설정·잘린 복원 rollback을 포함합니다. 집중 테스트 102개에서는 중복/동시 등록·자정 경계·원자적 등록 rollback·DB 제약·migration 보존, 등록/복원 경쟁·미완료 작업 보류와 완료 작업 보존을 확인했습니다. 실제 custom dump에는 실행 중 가짜 생성 작업을 포함해 ID·입력·backoff 복원과 token/lease 무효화·전역/작업 보류를 검사했고, 새 FULL 성공 후에도 신규 등록이 차단됨을 확인했습니다. 미저장 변경 유실 방지를 보완한 최종 코드로 전체 검증을 재실행했습니다. 일반/잠금 조회의 미저장 변경 거부·flush 후 보존과 변경 없는 캐시의 최신 값 갱신을 포함한 회귀 13개를 추가했습니다. 첫 전체 실행의 스크립트 줄 길이 오류도 수정했으며 테스트 자원은 정리했습니다. 운영 앱/DB·실제 Vault·LLM·Windows 수동 검증은 이번 변경에서 실행하거나 수정하지 않았습니다. 생성 실행기·퀴즈 API/UI·재개 명령은 후속 구현입니다.
