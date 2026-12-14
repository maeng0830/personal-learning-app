# 로컬 실행과 개발·검증

이 문서는 WSL에서 `personal-learning-app`의 실행 기반을 설치하고, DB 스키마를 적용한 뒤 로컬 브라우저로 연결하는 절차를 설명합니다. 시작 순서는 **비밀 설정 생성 → 이미지 빌드 → DB 준비 대기 → migration → 앱 실행**입니다. 설정·보호 경계는 [실행·인증 설계](design/runtime-and-auth.md), 기능별 진행 상태는 [구현 계획](implementation-plan.md)을 따릅니다.

현재 코드는 React 로그인 화면, 인증·health·scope 관리·지식 가져오기/이력·출제 자격 조회 API, 전용 PostgreSQL과 migration, 로컬 관리자 초기 설정·재설정을 제공합니다. import 전용 토큰의 로컬 발급·목록·폐기와 Bearer 인증도 제공합니다. 로컬 복원 준비와 학습 단위·Recipe·날짜별 세션/생성 작업, 슬롯·비공개 문항·전체 근거와 답변 원본·확신도·접수 순번과 주관식 채점 작업의 내부 등록/조회·복원 보류와 불변 채점 결과·학습 이벤트·replay 작업 등록/조회와 재계산 필요 표시·복원 보류도 제공합니다. 학습 계산 결과의 내부 저장/조회 기반을 추가했으며 replay 점유·lease 갱신/반납·일관된 입력 읽기도 내부 함수로 제공합니다. replay 계산/최종 게시와 생성·replay 실행기, import 무효화·학습 제외를 연결했습니다. 후보/Recipe 선정과 Today 조회/생성·공개 문항 조회 API도 제공합니다. 답변 제출/결과 조회·주관식 대역 채점 실행·재시도·학습 반영도 제공합니다. Today·풀이·확신도 제출·결과 UI도 제공합니다. 이력·게시된 학습 현황 API와 UI도 제공합니다. 관리자 화면에서 출제·채점의 LLM 설정을 저장할 수 있습니다. 운영에서 OpenAI 전송은 기본 차단되며, 설정 화면에서 이번 달 예산과 차단 여부를 확인할 수 있습니다. migration은 인증·지식·학습 스키마와 기술용 전역 복구 행 하나를 생성하며 관리자·시도 제한 행·예제 지식·학습 이력·LLM 설정은 자동으로 넣지 않습니다. 기존 운영 앱에 반영하려면 아래 업데이트 절차로 이미지를 갱신해야 합니다.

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

### 오늘의 학습과 문제 이동

오늘 화면에서 공개된 질문을 선택하거나 **이어서 풀기**로 첫 미제출 문제를 엽니다. 문제 번호로 이동하는 동안 입력을 유지합니다. 다른 화면을 열거나 새로고침하면 제출하지 않은 내용은 사라집니다. 연결이 끊기면 먼저 **저장 상태 확인**을 누르세요. 채점 중인 답변과 미채점 답변은 합산 점수에서 제외됩니다.

준비 중에는 자동으로 상태를 조회합니다. 서버가 새로 시작하거나 재개할 수 있다고 확인한 경우에만 비용 안내와 시작 버튼이 표시됩니다. 실패로 종료된 날에는 추가 출제하지 않습니다.

### 브라우저 로그인과 세션

`http://localhost:18080`에서 관리자 비밀번호로 로그인합니다. 관리자 미설정 상태에서는 로컬 초기 설정을 안내합니다. 로그인 전에도 **사용 가이드**(`/help`)에서 설정과 학습 방법을 확인할 수 있습니다. 로그인 후에는 왼쪽 메뉴에서, 좁은 화면에서는 상단의 **메뉴 열기**에서 가이드를 찾을 수 있습니다. **내 계정**을 펼치면 로그인 만료 시각과 로그아웃 버튼이 표시됩니다.

앱은 최초 접속·새로고침·다시 포커스될 때 `GET /api/v1/auth/session`으로 상태만 확인합니다. 가이드 열기와 인증 요청은 출제를 시작하지 않습니다. 단, 기본 주소나 `/login`에서 로그인에 성공하면 **오늘의 학습**으로 진입해 출제 조건에 따라 유료 호출이 발생할 수 있습니다. 설정부터 확인하려면 `/settings/llm`에서 로그인하세요.

로그인은 발급 시점부터 정확히 7일 유지되며 조회·활동·앱 재시작으로 연장하지 않습니다. `pla_session`은 HttpOnly·SameSite=Strict·host-only 쿠키로 발급하고 DB에는 원문 대신 SHA-256 digest를 저장합니다. `APP_ORIGIN`이 HTTPS이면 Secure도 적용합니다. CSRF 토큰은 화면 메모리에만 보관하며 쿠키·CSRF를 localStorage나 sessionStorage에 저장하지 않습니다. 로그아웃은 현재 세션만, 로컬 비밀번호 재설정은 모든 세션을 무효화합니다.

로그인 시도는 DB 시각 기준 5분 동안 전체 5회로 제한합니다. 올바른 형식의 성공·실패 요청을 모두 세며 성공·프로세스 재시작으로 횟수를 초기화하지 않습니다. 초과 시 429와 `Retry-After`를 반환하고 해시를 검증하지 않습니다. 고정 시간 창의 경계에서는 짧은 시간에 최대 10회를 허용할 수 있습니다.

로그인·로그아웃 POST는 정확한 `Origin`과 JSON을 요구하며 로그아웃은 유효 세션·`X-CSRF-Token`도 검사합니다. `localhost`와 `127.0.0.1`은 다른 Origin이므로 설정한 주소로 접속합니다. 비밀번호 JSON은 스트리밍 중에도 최대 4 KiB로 제한합니다. Origin·CSRF 오류는 403, JSON 형식은 415/422, 크기 초과는 413입니다. 비밀번호·토큰 원문은 오류 응답이나 로그에 포함하지 않습니다.

403 중 `ORIGIN_REJECTED`는 접속 주소와 포트 번호를, `CSRF_REJECTED`는 로그인 상태를 확인하도록 안내합니다. 401에서는 개인 화면을 닫고 다시 로그인하도록 안내합니다. 503·연결 실패에서는 장애를 비밀번호 오류나 확정 로그아웃으로 처리하지 않으며 서버가 다시 준비되면 재시도 시 DB의 세션 상태를 조회합니다. 로그아웃과 scope 관리의 POST/PATCH가 관리자 인증·Origin·CSRF 보호를 사용하며 이후 개인 데이터 API도 같은 인증·잠금 계약을 적용해야 합니다.

### 출제와 채점의 LLM 설정

[앱 업데이트](#3-중지재개업데이트)로 `0021_llm_execution`까지 적용한 뒤 관리자 메뉴의 **LLM 설정** 또는 `http://localhost:18080/settings/llm`을 엽니다. 키가 없어도 기동·로그인·설정 조회·이력 조회는 가능합니다. 유료 작업이나 계산 기록이 있는 DB는 이전 버전으로 내릴 수 없으므로 업데이트 전에 백업합니다.

1. 저장을 사용하려면 서버 비공개 환경 또는 운영용 `.env`에 `OPENAI_API_KEY`를 지정합니다. 키는 브라우저에 입력하지 않습니다. 파일 권한은 `0600`을 유지하며 키나 Compose 설정 전체를 로그·작업 기록에 남기지 않습니다.
2. 환경을 변경하면 `docker compose up -d --wait --wait-timeout 60 app`으로 컨테이너에 새 환경을 반영하고 화면을 새로고침합니다. 앱은 키의 문자 형식만 확인합니다. 테스트용 Compose는 키를 빈 값으로 덮어쓰고 DB 서비스에는 전달하지 않습니다.
3. 각 목적에서 모델, 최대 출력 토큰과 제한 시간을 직접 선택·입력하고 해당 목적의 저장 버튼을 누릅니다. 현재 지원 모델은 `gpt-6-luna`와 `gpt-6.2-sol`입니다. 모델·옵션의 기본값은 없습니다.
4. 저장 후 표시된 버전을 확인합니다. 충돌이 발생하면 작성 중인 내용을 확인하고 해당 목적의 최신 설정을 불러온 뒤 다시 편집합니다. 두 목적의 사용 가능 상태가 갱신되며 다른 목적의 입력은 유지됩니다. 다른 목적에도 버전 충돌이 있으면 그 설정도 별도로 불러옵니다. 선택했던 모델이 목록에서 빠졌다면 사용할 모델을 직접 다시 선택합니다.

설정 조회·저장에는 모델 호출이나 요금이 발생하지 않습니다. [설정 상태와 API](design/llm-execution.md#5-2-목적별-설정-관리)를 참고하세요. 두 목적의 설정과 키만으로는 외부 전송이 허용되지 않습니다.

**운영 전송은 기본 차단입니다.** 운영자가 [데이터 처리 조건](https://developers.openai.com/api/docs/guides/your-data), 프로젝트의 모델 접근 권한과 [단가](https://developers.openai.com/api/docs/pricing)를 검토하고, 자료 전송과 [입력 토큰 계산](https://developers.openai.com/api/docs/guides/token-counting)의 별도 과금 가능성 및 유료 모델 호출을 모두 수용할 때만 `OPENAI_EXECUTION_APPROVAL=count-cost-risk-data-and-paid-approved`를 설정합니다. 기존 `free-count-data-and-paid-approved` 값으로는 전송할 수 없습니다. 변경 전 실행 중이거나 대기 중인 작업을 확인합니다.

- 앱은 모델 호출 시도별로 비용을 예약합니다. 계산 요청 자체의 별도 요금은 확인되지 않았으며 앱의 예약과 정산에 포함되지 않습니다. [앱 전용 키에 월 지출 한도](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform)도 설정합니다. 공급자의 차단에는 지연이 있을 수 있습니다. 첫 주에는 같은 기간·프로젝트의 공급자 사용량과 앱 원장을 대조합니다. 별도 요금이 확인되면 전송을 끄고 예약 기준을 재검토합니다.
- 계산 요청에도 문항별 검증 자료를 보내며, 주관식 채점에는 제출 답변도 포함됩니다. 계산 성공 후 같은 자료가 모델 요청에도 포함됩니다. 허용 또는 해제 시 위 2번 명령으로 앱을 다시 만듭니다. 해제하려면 서버의 변수를 비워 둡니다. 개발·테스트 Compose는 전송 승인을 비웁니다.
- 허용 후 기존 실행 대기 작업은 재개될 수 있습니다. 새 출제는 실제 오늘 화면 진입 시 생성 POST로 시작합니다. 기동이나 설정 저장, 조회만으로 새 세션을 만들지 않습니다. 계산 실패는 자동 재전송하지 않으며, 출제는 공개 가능한 문항만 남기거나 당일 종료하고 채점은 답변을 보존해 최종 미채점으로 표시합니다.
- **이번 달 공용 예산**에서 서울 기준 월 한도 USD 10, 확정·조정액, 미확정 예약과 잔액을 확인합니다. 미확정 예약도 잔액에서 차감합니다. 비용 대조 안내가 보이면 아래 복원 비용 확인 절차를 따릅니다. 잔액이 양수여도 호출 상한을 예약할 수 없으면 전송을 보류합니다.

### 모델 호출별 토큰과 비용 조회

로그인 후 **사용량 및 비용**(`/settings/usage`)에서 월을 선택하고 호출을 펼치면 예약과 정산, 토큰 상세와 HTTP 상태를 볼 수 있습니다. `GET /api/v1/llm/usage`는 관리자 전용이며 `month=YYYY-MM`(기본 서울 이번 달), `page=1`(최근 순 20건)를 받습니다. 월 요약과 일자·목적·모델별 합계는 페이지와 관계없이 해당 월 전체를 기준으로 합니다. 정산 전이라도 미확정 응답에 기록된 토큰은 포함하며, 나중에 정산되면 정산 응답을 한 번만 셉니다. 공급자 조회나 유료 호출은 수행하지 않습니다.

아래 명령은 운영 DB에서 최근 모델 호출 시도 20건을 읽습니다. 앱의 DB 계정으로 실행하며 키·문항·답변·근거 본문은 출력하지 않습니다. 재시도는 각각 한 행이고 여러 문항을 묶은 한 번의 시도도 한 행입니다.

```bash
docker compose exec -T db sh -ec 'exec psql -X -v ON_ERROR_STOP=1 -U "$APP_DB_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
SELECT r.reserved_at AT TIME ZONE 'Asia/Seoul' AS time_kst, r.attempt_id,
       r.call_snapshot #>> '{policy,purpose}' AS purpose,
       r.call_snapshot #>> '{policy,model}' AS model,
       last_event.status AS event_status, last_event.http_status, last_event.error_code,
       r.call_snapshot ->> 'input_token_bound' AS counted_input,
       coalesce(e.receipt, u.receipt) #>> '{usage,input_tokens}' AS input_tokens,
       coalesce(e.receipt, u.receipt) #>> '{usage,output_tokens}' AS output_tokens,
       coalesce(e.receipt, u.receipt) #>> '{usage,cached_tokens}' AS cached_tokens,
       coalesce(e.receipt, u.receipt) #>> '{usage,reasoning_tokens}' AS reasoning_tokens,
       r.reserved_usd, e.amount_usd AS settled_usd, a.amount_usd AS reconciled_usd
FROM llm_reservations r
LEFT JOIN llm_cost_events e ON e.attempt_id = r.attempt_id AND e.status = 'SETTLED'
LEFT JOIN llm_cost_events u ON u.attempt_id = r.attempt_id AND u.status = 'UNCONFIRMED'
LEFT JOIN LATERAL (
    SELECT status, receipt ->> 'http_status' AS http_status, error_code
    FROM llm_cost_events WHERE attempt_id = r.attempt_id
    ORDER BY recorded_at DESC, occurrence DESC, status LIMIT 1
) last_event ON true
LEFT JOIN LATERAL (
    SELECT amount_usd FROM llm_attempt_checks
    WHERE attempt_id = r.attempt_id ORDER BY review_no DESC LIMIT 1
) a ON true
ORDER BY r.reserved_at DESC, r.attempt_id LIMIT 20;
COMMIT;
SQL
```

- `event_status`는 마지막 비용 이벤트이며 비어 있으면 아직 이벤트가 기록되지 않은 상태입니다. `http_status`와 `error_code`는 해당 응답의 HTTP 상태와 앱의 오류 분류입니다. 예를 들어 `429`와 `PERMANENT_ERROR`만으로는 거절 사유나 실제 청구액을 확정할 수 없습니다.
- `counted_input`은 사전 계산값입니다. `input_tokens`와 `output_tokens`는 응답에 기록된 사용량입니다. 비용이 미확정인 경우에도 토큰 수를 확인할 수 있습니다. 캐시 읽기는 입력에, 추론은 출력에 이미 포함됩니다.
- 비용 원장에서는 수동 대조액(`reconciled_usd`), 사용량과 단가로 계산한 정산액(`settled_usd`), 미확정 예약액(`reserved_usd`) 순으로 처음 값이 있는 열 하나만 사용합니다. 정산액이 비어 있어도 무료로 간주하지 않습니다. 과금 이상 여부는 관리자 예산 화면에서 확인하며, 복원 시 월별 조정액은 개별 시도에 배분하지 않습니다.
- `llm_input_counts`는 논리 요청별 계산 의도와 본문 해시, 성공 시 입력 토큰 수를 보존합니다. 계산 결과를 재사용한 재시도도 있으므로 위 표의 행 수로 계산 API 호출 수를 추정하지 않습니다. 계산 후 모델 예약에 이르지 못한 요청은 위 표에 나타나지 않습니다.

### 검토 파일과 승인 요청

[검토함과 정정 연동 설계](design/correction.md)의 관리자 API는 `0022_review_requests` 적용 후 사용할 수 있습니다. 검토 이력을 가진 DB는 이전 버전으로 내릴 수 없으므로 업데이트 전에 백업합니다. 로그인 후 **검토함**(`/knowledge/issues`)에서 파일 ID를 입력하고 수정 이유·근거·적용 조건과 노트 한 곳의 원문·교체 범위를 확인합니다. 경로나 확장자는 입력하지 않습니다. 외부 전달은 로컬 명령으로 수행합니다.

1. 등록한 범위의 최신 FULL에 오류 의심 Claim과 차단 이슈 ID를 먼저 반영합니다. 검토 파일은 같은 범위의 `reviews/`에 메타데이터와 함께 게시합니다.
2. 관리자 세션과 Origin·CSRF 검증을 거쳐 `POST /api/v1/knowledge/review-imports`에 파일의 `manifest_id`만 보냅니다. 기존 import 토큰은 사용할 수 없습니다. `REVIEW_SOURCE_CHANGED`가 발생하면 FULL 반영 상태와 대상 snapshot·내용·차단 ID를 점검한 뒤 다시 요청합니다.
3. `GET /api/v1/knowledge/issues/{id}`에서 원문·교체 문구·근거·현재 버전을 확인합니다. 승인 시 해당 버전과 두 hash를 제출합니다. 충돌하면 새 제안을 검토합니다. 기존 승인을 보정해 재사용하지 않습니다.
4. 응답이 유실되면 상세 이력에서 요청 ID를 확인하고 `GET /api/v1/knowledge/corrections/{request_id}`를 조회합니다. `PENDING_EXECUTION`은 원본 변경을 기다리는 상태입니다. 이 단계에서 앱은 노트를 수정하거나 차단을 해제하지 않습니다.

### 정정 요청 전달과 결과 수입

`0023_correction_results`까지 적용한 후 일반 사용자로 실행합니다. 승인한 교체 범위와 원문은 비공개 자료입니다. [전달 계약](design/correction.md#6-2-전달-계약)을 따르며 표준 출력의 JSON을 로그나 저장소에 남기지 않습니다. 예시의 `knowledge`는 등록한 scope 키입니다. 외부 실행자에게 전달할 때만 비공개 임시 파일을 만듭니다.

```bash
request_file=$(mktemp) && docker compose exec -T app python -m personal_learning_app.review_sync export knowledge > "$request_file"
```

성공한 명령의 출력만 사용합니다. 사용자가 시작한 Vault 작업에 해당 파일을 전달하고, 처리 후에는 민감한 파일을 정리합니다. 승인 대기 중인 내용을 다시 내보내도 같은 요청 ID를 사용합니다. `blocked_request_ids`는 최신 자료와 일치하지 않는 요청입니다. 원본에 직접 적용하지 말고 대상과 실행 이력을 먼저 확인합니다.

Vault 실행자가 요청별 결과 파일과 메타데이터를 등록한 export의 `results/`에 게시하면 파일 ID를 지정합니다. 예시의 ID는 실제 결과 ID로 바꿉니다.

```bash
docker compose exec -T app python -m personal_learning_app.review_sync receive knowledge-result-17 knowledge-result-18
```

입력 순서대로 한 줄에 한 건의 JSON을 출력합니다. `index`는 1부터 시작합니다. 읽기·검증·저장 실패 시 해당 항목에 오류 코드를 표시하고 나머지를 처리한 뒤 종료 코드 1을 반환합니다. 0은 결과 파일 수입에 성공했다는 의미이며, 원문 적용 여부는 각 요청의 `status`로 확인합니다.

- `APPLYING`은 실행 중입니다. `FAILED_RETRYABLE`은 같은 요청을 다시 내보낼 수 있습니다. `FAILED_CONFLICT`는 최신 원문 기준의 새 수정안과 재승인이 필요합니다.
- `SYNCING`은 적용 후 검증 대기입니다. [결과 형식과 전이](design/correction.md#결과-형식과-전이)에 맞는 최신 FULL을 가져오고 불일치가 계속되면 실행자가 발행한 최신 증빙을 대조합니다. 완료된 요청에는 다른 적용 결과를 덮어쓰지 않습니다.
- `COMPLETED`는 수정과 검증을 확인한 상태입니다. 학습 편입 승인과 원본 답변, 기존 학습 이력을 바꾸지 않습니다.

### 정정된 Claim의 학습 승인

`0024_correction_study` 적용 전 DB를 백업합니다. 학습 승인 이력을 저장한 뒤에는 이력을 버리는 다운그레이드를 거절합니다.

1. **검토함**에서 정정 확인이 끝난 이슈를 열고 **정정 내용 학습**에서 Claim 하나를 선택합니다.
2. 수정 이유와 현재 내용·적용 조건·근거를 읽습니다. 정정 당시와 내용이 다르면 두 버전을 비교합니다. 동기화 중이거나 최신 검증이 유효하지 않다면 먼저 원인을 확인합니다.
3. 확인란을 선택하고 **학습 범위에 추가**를 누릅니다. 다른 Claim은 자동으로 승인되지 않습니다. 다른 이슈의 차단이 남아 있으면 해당 이슈도 따로 확인합니다.
4. 검토 중 새 FULL이 들어왔다면 최신 내용을 확인한 뒤 다시 결정합니다. 통신 오류가 나면 상세 화면에서 승인 여부부터 확인합니다. 같은 내용의 학습 승인을 반복해도 점수나 학습 이벤트가 추가되지 않습니다.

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

USER_AUTHORED라도 현재 학습 hash·유효한 출처·검증·목표·동기화 상태·차단 조건을 모두 충족해야 허용합니다. USER_APPROVED는 유효한 앱 승인 기록이 없으면 APPROVAL_REQUIRED로 보류합니다. 문항 생성과 사용 시 모든 핵심 Claim을 다시 검사합니다.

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

일시 중지하려면 저장소 루트에서 다음 명령으로 두 서비스가 중지됐는지 확인합니다. 진행 중인 제출·가져오기가 끝난 뒤 중지하고, 외부 요청 중에 중단됐다면 응답을 받지 못한 시도도 과금됐을 수 있으므로 재개 후 이력과 비용을 확인합니다.

```bash
docker compose stop
docker compose ps --all
```

같은 버전으로 재개할 때는 다음 명령으로 앱과 DB가 준비됐는지 확인합니다.

```bash
docker compose up -d --wait --wait-timeout 60 && curl --fail http://localhost:18080/health/ready
```

`stop`은 컨테이너와 데이터를 보존하며 명시적으로 중지한 상태를 유지합니다. `up`은 기존 컨테이너를 재개합니다. Docker 데몬이 다시 시작될 때는 `restart: unless-stopped`가 기존 서비스를 복구하지만, 삭제한 컨테이너를 새로 만들거나 migration을 대신하지 않습니다.

### 업데이트 순서

먼저 **기존 버전**에서 대상 프로젝트와 DB 상태를 확인합니다. 아래 예시는 기본 운영 프로젝트입니다. DB까지 중지했다면 기존 설정으로 DB만 먼저 시작합니다. 앱을 중지하고 현재 커밋과 백업 경로를 함께 기록합니다. 백업 중에는 다른 관리 명령도 실행하지 않습니다.

```bash
(
  set -e
  git rev-parse HEAD
  docker compose ps --all
  docker compose stop app
  python3 scripts/manage-db.py backup
)
```

백업 성공을 확인한 뒤 검토한 새 버전으로 코드를 갱신하고 환경 설정의 변경 사항을 확인합니다. 아래 명령은 같은 DB 볼륨을 사용하는 앱 업데이트용입니다. PostgreSQL 메이저 버전 변경은 별도 이관 계획이 필요합니다.

```bash
(
  set -e
  docker compose build app
  docker compose up -d --wait --wait-timeout 60 db
  docker compose run --rm --no-deps app alembic upgrade head
  docker compose up -d --wait --wait-timeout 60 app
  curl --fail http://localhost:18080/health/ready
)
```

준비 응답과 세션 상태를 확인한 뒤 기존 응답·학습 이력·검토 결과·월 비용을 대조합니다. 점검을 위해 오늘 화면에 들어가면 출제 요청이 시작될 수 있으므로 피합니다. 기존 DB 재기동에는 `prepare-restore`를 실행하지 않습니다.

중지·백업·빌드·DB 준비 대기·migration 중 하나라도 실패하면 후속 단계를 실행하지 않습니다. migration 실패 시 자동 downgrade·DB 초기화·볼륨 삭제를 하지 않습니다. DB 스키마가 바뀐 뒤 구버전 이미지만 실행하는 것을 복구 절차로 사용하지 않습니다. 운영 DB를 보존하려면 `docker compose down --volumes`를 실행하지 않습니다.

### 전체 DB 백업

DB가 실행 중일 때 저장소 루트의 일반 WSL 사용자 터미널에서 실행합니다. 호스트에는 Python 3.10 이상과 Docker Compose만 필요하며 PostgreSQL 클라이언트를 따로 설치하지 않습니다.

```bash
python3 scripts/manage-db.py backup
```

기본 대상은 `.env`의 접속 설정을 사용하는 `personal-learning-app` 프로젝트입니다. 도구는 앱 DB 전체를 `pg_dump --format=custom`으로 읽으며 테이블을 선택해서 제외하지 않습니다. 앱을 실행한 상태에서도 DB의 일관된 스냅샷을 얻지만, 업데이트 전에는 위 절차처럼 앱을 먼저 중지해 후속 쓰기를 막습니다. DB까지 중지했다면 먼저 `docker compose up -d --wait --wait-timeout 60 db`로 준비합니다. 백업 실패 시 업데이트를 중단하고 기존 DB를 보존합니다.

성공하면 `.local/backups/<UTC시각>-<무작위값>.dump` 경로를 출력합니다. `.local/`과 백업 디렉터리는 현재 사용자 소유·`0700`, 백업 파일은 `0600`이어야 합니다. 도구는 기존 디렉터리의 권한을 임의 변경하지 않고 맞지 않으면 실패합니다. 덤프 종료·파일 동기화 후 같은 디렉터리에서 완료 파일을 원자적으로 게시하며 기존 백업을 덮어쓰지 않습니다. 실패·Ctrl+C의 임시 파일은 정리하고, 강제 종료로 남은 `.incomplete-*`는 완료 백업으로 사용하지 않습니다.

접속에는 DB 컨테이너의 기존 환경과 로컬 소켓을 사용합니다. DB 비밀번호를 명령행에 넣거나 호스트 포트를 공개하지 않습니다. 백업에는 비밀번호 해시·세션·지식·응답·정정 이력·비용 원장이 포함됩니다. Git·이미지·공개 동기화 폴더에 넣지 않습니다. 같은 디스크가 손실될 경우에 대비해 별도 장치에 복사할 때도 암호화하고 접근을 제한합니다.

프로젝트 이름이나 설정 파일을 바꿨다면 백업 시 둘 다 실제 대상에 맞춰 지정합니다. `--project`의 기본값은 `.env`의 `COMPOSE_PROJECT_NAME`으로 자동 변경되지 않습니다.

```bash
python3 scripts/manage-db.py backup --project personal-learning-app-dev --env-file .env.test
```

### 백업 보관과 복원 점검

운영자가 **매일 1회와 업데이트 직전마다** 수동으로 백업합니다. 예약 실행·별도 장치 복사·삭제는 자동화하지 않습니다. 날짜와 주차는 서울 시각을 적용합니다.

- 오늘을 포함한 최근 7일은 날짜별 마지막 성공본을 보관합니다. 그 이전은 월요일부터 일요일까지 주별 마지막 성공본을 최근 4개 보관합니다. 일별 보관과 겹치는 파일은 한 번만 보관합니다.
- 누락된 날은 다음 실행 때 즉시 백업하고 공백을 기록합니다. 새 백업에 실패했다면 기존 성공본을 유지합니다. 업데이트 직전 백업은 새 버전에서 이력과 비용을 확인할 때까지 별도로 보존합니다.
- 매월 1회와 보관본 교체 전에는 최근 성공본으로 아래 격리 복원을 점검합니다. 점검 일시·백업 파일명·코드 버전·성공 여부와 실패 단계를 비공개로 기록합니다. 새 복원이 검증될 때까지 마지막 복원 확인본을 유지합니다. 다른 필수 보관본과도 겹치지 않는 파일만 운영자가 확인해 정리합니다.

### 새 프로젝트에 격리 복원

백업 완료 시 출력된 실제 경로로 실행합니다. 다음 파일명은 자리 표시자이므로 보유한 백업 이름으로 바꿉니다.

```bash
python3 scripts/manage-db.py restore .local/backups/실제-백업-파일.dump
```

복원 대상은 매번 새 `pla-restore-<무작위값>` 프로젝트·DB 볼륨입니다. 기존 프로젝트를 대상으로 지정하는 옵션이 없고, 같은 이름의 컨테이너·볼륨이 발견되면 중단합니다. DB만 시작하며 DB 포트·웹 앱은 공개하지 않습니다. 원본 컨테이너·DB·볼륨은 변경하지 않습니다. 백업은 현재 사용자 소유의 `0600` 일반 파일이어야 하며 심볼릭 링크·다른 형식은 거부합니다.

`pg_restore --single-transaction`으로 전체 스키마·데이터·시퀀스·제약을 복원하고 중간 실패 시 되돌립니다. 소유권·GRANT/REVOKE는 복사하지 않고 새 DB에 초기화한 앱 전용 role을 소유자로 사용합니다. 서버 공통 role·DB 비밀번호·`.env`·Vault 원본·이미지는 DB 백업의 대상이 아닙니다. 별도 ACL이나 확장을 도입하면 이 절차의 호환성도 다시 검증해야 합니다. 형식·옵션의 의미는 [PostgreSQL 18 pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html)와 [pg_restore](https://www.postgresql.org/docs/18/app-pgrestore.html)를 따릅니다.

복원 완료 시 도구가 해당 프로젝트 이름을 포함한 후속 명령을 출력합니다. 일반 사용자 터미널에서 아래 1~4번에 해당하는 명령부터 실행합니다. 모든 명령의 `-p`가 방금 만든 격리 프로젝트를 가리키는지 확인합니다. 마지막 삭제 명령은 복원 절차에 포함되지 않습니다.

1. 호환되는 현재 코드의 앱 이미지를 빌드합니다.
2. 해당 격리 DB에 `alembic upgrade head`를 실행합니다. 백업보다 코드가 오래됐거나 migration이 실패하면 중단하고 호환되는 코드를 준비합니다. 자동 downgrade·강제 revision 변경은 하지 않습니다.
3. **출력된 격리 프로젝트의** `run --rm --no-deps app python -m personal_learning_app.recovery prepare-restore`를 대화형으로 실행합니다. 웹 앱·작업 실행기가 중지된 복원 대상인지 확인한 뒤 `RESTORE`를 입력합니다. 이어서 복원하는 백업을 만든 **서울 기준 월**을 `YYYY-MM` 형식으로 입력합니다. 파일명의 UTC 시각을 서울 시각으로 변환해 확인합니다. 예를 들어 `20261231T160000Z`는 서울 기준 `2027-01`입니다. 미래 월이나 잘못된 형식은 거부합니다. 같은 트랜잭션에서 유효 import 토큰을 모두 폐기하고 모든 scope를 `BLOCKED`·`requires_new_revision=true`·`RESTORE_REQUIRED`로 표시하며 진행 중 import의 점유/이전 상태를 초기화합니다. 이미 폐기된 시각·head·불변 지식·등록 경로/version·enabled·관리자/세션·학습 이력은 보존합니다. 등록이나 관리자가 없는 DB도 같은 명령을 실행할 수 있습니다. 전역 복구 epoch와 `recovery_required=true`·`projection_rebuild_required=true`를 기록하고 미완료 생성 작업을 `BLOCKED_BY_RECOVERY`로 보류합니다. 원래 작업 상태·입력 snapshot·다음 실행 시각은 보존하고 실행 token/lease·이전 재개 승인을 지웁니다. 이미 보류 중이면 같은 epoch를 유지하고 완료/최종 실패 작업은 바꾸지 않습니다. 미완료 주관식 채점 작업도 같은 epoch로 보류하고 기존 상태·요청·backoff를 보존하며 token/lease를 해제합니다. 슬롯·문항·정답/rubric·입력 Claim 근거는 보존하며 준비 명령이 다시 생성하거나 공개하지 않습니다. 성공 출력의 생성/채점 작업 수는 각각 이번 실행에서 새로 보류한 개수입니다.
4. 같은 격리 프로젝트의 `run --rm --no-deps app python -m personal_learning_app.admin reset-password`를 대화형으로 실행합니다. `RESET` 확인과 새 비밀번호 숨김 입력을 마치면 복원된 모든 세션이 삭제됩니다. 관리자가 없던 백업만 `init`으로 초기 설정합니다.

`run`은 서비스 포트를 게시하지 않으며 웹 서버를 시작하지 않습니다. 비밀번호나 확인 문구를 인자·파이프·환경변수로 전달하거나 `-T`를 추가하지 않습니다. 백업 시점의 과거 세션과 토큰이 다시 유효해질 수 있으므로 복원 준비와 재설정 전에는 웹 앱을 시작하지 않습니다. 단계 하나라도 실패하면 후속 단계를 멈추고 앱을 시작하지 않습니다. 복원 준비는 실패 시 전체 rollback하며, commit 응답 유실 등으로 결과가 불확실하면 다시 실행합니다. 이미 폐기한 토큰의 시각은 바뀌지 않습니다. 이 도구는 운영 DB 교체나 격리 데이터를 운영으로 합치는 기능을 제공하지 않습니다.

**정기 점검**에서는 관리자 설정 후 출력된 `resume-jobs --dry-run`과 `reconcile-costs --dry-run`까지만 실행합니다. 두 조회의 복구 ID가 일치하고 작업 전역 보류·비용 확인 필요 상태, 대조 시작 월과 미확정 예약이 백업 당시 기록과 맞는지 확인합니다. 이전 미확인 기간이 있다면 시작 월이 백업 월보다 이를 수 있습니다. 목록이 예상과 다르면 점검 실패로 기록하고 백업과 격리 DB를 보존합니다. 토큰 발급·FULL 반영·재개 승인·비용 승인·웹 앱 기동은 생략합니다.

**실제 복구**에서 필요한 import 토큰은 위 로컬 관리 명령에 **같은 격리 프로젝트 접두사**와 비공개 폴더 mount를 적용해 새 파일로 발급하고, 이전 토큰 파일을 다시 사용하지 않습니다. 복원 준비 명령은 파일을 읽거나 토큰을 자동 재발급하지 않습니다. Vault/adapter에서 현재 전체 상태를 복원 head와 이미 게시된 revision보다 높은 새 revision의 FULL로 내보냈는지 먼저 확인합니다. 각 scope는 해당 FULL의 명시적 import 성공으로만 scope 차단이 해제됩니다. 학습 전역 보류와 생성 작업 보류는 FULL로 해제되지 않습니다. 과거/동일 head의 NOOP·재활성화·앱 재시작·비밀번호 재설정은 차단을 해제하지 않으며 최신 export가 없거나 import가 실패한 scope는 계속 차단됩니다. CLI가 실제 Vault의 최신성이나 웹 앱 중지 여부를 자동 판별하지 않으므로 운영자가 확인합니다.

`manage-db.py restore` 실패·취소 시 생성한 격리 프로젝트 이름을 먼저 출력하고 해당 DB를 중지합니다. 실패한 격리 볼륨은 조사할 수 있도록 남기며 원본·백업은 지우지 않습니다. 오류 원문에는 개인 SQL이 들어갈 수 있어 도구가 그대로 출력하지 않습니다. 설정 파일·Docker/DB 상태·파일 권한/형식·디스크 공간을 확인합니다.

검증이 끝난 격리 DB만 삭제하려면 도구가 출력한 마지막 `down --volumes --remove-orphans` 명령을 사용합니다. 삭제 대상의 `-p`가 출력된 `pla-restore-...`인지 확인합니다. 운영 프로젝트의 볼륨 삭제 명령으로 바꿔 실행하지 않습니다.

### 학습 작업의 명시적 재개

복원 준비·관리자 비밀번호 재설정 후 필요한 scope에 새 revision의 FULL을 가져옵니다. 재시작·비밀번호 변경·FULL 성공만으로 학습 전역 보류를 해제하지 않습니다. 복원 도구가 출력한 **동일 격리 프로젝트의 `run --rm --no-deps app` 접두사** 뒤에 다음 명령을 붙입니다. 운영 프로젝트 명령으로 바꿔 실행하지 않습니다.

```text
python -m personal_learning_app.recovery resume-jobs --dry-run
python -m personal_learning_app.recovery resume-jobs
```

첫 명령은 일반 사용자의 읽기 전용 계획 조회이며 TTY가 없어도 됩니다. epoch와 작업 ID/종류·현재/이전 상태·동작/사유 코드만 출력합니다. 답변·근거·키·토큰은 출력하지 않습니다. 두 번째 명령은 일반 사용자의 대화형 TTY에서 계획을 다시 조회하고 `RESUME` 확인을 받습니다. 비밀번호 재설정 완료를 먼저 확인하며 이 확인은 비밀번호 변경을 대신하지 않습니다. 쓰기 명령에 `-T`를 추가하거나 확인 문구를 파이프로 전달하지 않습니다.

적용 직전에 epoch·head/등록 version·고정 입력·작업/시도/확정 결과를 다시 대조합니다. 확인 중 데이터나 날짜가 바뀌면 `다시 조회` 안내와 함께 적용하지 않습니다. 중간 실패는 모두 rollback합니다. dry-run 결과 파일이나 지난 승인을 실행 권한으로 사용하지 않습니다. migration `0017_recovery_replay_heads`는 복구 replay가 확인한 head와 이전 작업의 `RECOVERY_SUPERSEDED` 사유를 보존하므로 현재 코드의 `alembic upgrade head`가 선행되어야 합니다.

- `APPROVE / TODAY_POST_REQUIRED`: 당일 생성에 한 번만 승인을 기록합니다. 작업은 보류 상태이고, projection이 최신으로 게시된 뒤 실제 오늘 화면 POST에서만 기존 작업을 재개/마감합니다. 원래 예산 차단이었다면 `BLOCKED_BY_BUDGET`로 돌아가며 예산 회복만으로 실행하지 않습니다.
- `RESUME / EXISTING_JOB`: 채점의 고정 입력과 기존 시도를 사용합니다. QUEUED 또는 RETRY_WAIT로 돌리고 기존 예약·Retry-After를 앞당기지 않습니다. CLI는 호출하지 않으며 commit 후 앱 실행기가 처리합니다.
- `EXPIRE`, `FAIL`, `INVALIDATE`: 각각 과거 미공개 생성 종료, 통신 시도 소진의 최종 미채점, 영구 무효화 결과입니다. 점수를 임의로 0으로 만들거나 완료/최종 실패를 다시 대기로 바꾸지 않습니다.
- `REBUILD / LATEST_TARGET_REQUIRED`: 오래된 replay를 취소 이력으로 보존하고 최신 source/head의 재계산 필요를 등록합니다. 원래 다음 실행 시각을 보존합니다. 이전 projection은 실제 재계산 게시 전까지 신뢰 대기 상태입니다.
- `WAIT`: `LATEST_FULL_REQUIRED`, `GENERATION_PLAN_INVALID`, `GRADING_PLAN_INVALID`, `LEARNING_INPUT_INVALID`, `REQUIRES_REVIEW`, `NOT_CONFIGURED`, `BUDGET_UNAVAILABLE` 등의 사유를 해결한 뒤 로컬 명령으로 다시 검사합니다. 미준비 scope와 연결된 작업은 보류하되 다른 준비된 작업은 재개할 수 있습니다. 이후 FULL·월 변경·앱 기동이 개별 보류를 자동 해제하지 않습니다.
- `KEEP`: 같은 epoch의 승인이나 최신 replay가 이미 기록되어 있습니다. 반복 실행으로 승인 시각·논리 요청·시도·replay 작업을 중복 생성하지 않습니다. 복구 이력이 없으면 작업이 없다고 반환합니다.

OpenAI 호출이 필요한 작업은 고정한 설정에 맞는 단가·키·전송 승인이 없으면 `NOT_CONFIGURED`로 보류합니다. 답변 수락 시 이미 설정이 없었던 채점은 설정을 새로 적용하지 않고 미채점으로 마감합니다. 개발/테스트의 명시적 대역은 내부 서비스 검증에만 주입하며 CLI에 대역 활성화 옵션은 제공하지 않습니다. 과거 생성 종료·호출 없는 생성 마감 승인·replay 등록과 재검증은 사용할 수 있습니다. 작업 재개와 비용 확인은 별도 절차입니다. 복원 DB를 실제 서비스로 전환하는 절차도 별도 운영 범위입니다.

### 복원 후 비용 대조

복원된 DB의 예약만으로는 백업 이후의 지출을 확인할 수 없습니다. [비용 대조 계약](design/llm-execution.md#5-3b-복원-후-비용-확인)에 따라 작업을 재개해도 해당 복구 ID의 비용 확인 전에는 새 예약이 차단됩니다. `alembic upgrade head`를 마친 **복원 대상 프로젝트**의 일반 사용자로 도구가 출력한 동일한 `run --rm --no-deps app` 접두사를 사용합니다.

```text
python -m personal_learning_app.recovery reconcile-costs --dry-run
python -m personal_learning_app.recovery reconcile-costs
```

복구 ID별 대조 시작 월은 `prepare-restore`에서 저장합니다. 예를 들어 12월 백업으로 1월에 복원하고 비용 확인 전에 2월 백업을 만들어 다시 복원하면, 2월 백업에 남은 미확인 시작 월을 이어받아 12월부터 대조합니다. 이전 비용 확인이 완료되었다면 새 백업 월부터 시작합니다. 이전 버전에서 복원해 시작 월이 없다면 비용 승인을 보류합니다. 최초 미확인 백업 월을 확인하고 웹 앱·실행기를 중지한 뒤 [격리 복원 절차](#새-프로젝트에-격리-복원)의 복원 준비부터 다시 진행합니다. 이 과정에서 기존 import 토큰을 폐기하고 scope와 미완료 작업을 다시 차단합니다.

1. 첫 명령은 복구 ID, 비용 확인 필요 여부, 대조 시작 월, 서울 기준 월별 원장 합계와 미확정·과금 이상 시도를 읽기 전용으로 표시합니다. 작업 전역 보류 중에는 먼저 [작업 재개 절차](#학습-작업의-명시적-재개)를 완료합니다. 실행 중인 호출은 종료와 과금 확정을 기다립니다.
2. 앱 전용 프로젝트 또는 키의 증빙을 확보합니다. 제공자 집계가 확정됐는지, 다른 앱의 비용이 없는지, 예약 월 기준으로 귀속 가능한지 확인합니다. 식별 가능한 시도는 개별 금액이 필요합니다. **자료가 불충분하면 승인을 중단합니다.** 증빙 파일은 저장소 밖에 보관하고 로컬에서 `sha256sum`으로 해시를 계산합니다. 앱은 입력된 해시의 형식과 재사용 여부를 검사합니다. 파일의 진위·적용 기간·전용 여부는 운영자가 대조합니다.
3. 두 번째 명령은 대화형 TTY에서 실행합니다. 표시된 대조 시작 월이 이전 미확인 기간을 포함하는지 확인합니다. 증빙 종류는 `PROJECT` 또는 `KEY`, 담당자는 영문·숫자·점·밑줄·하이픈으로 된 1~64자 ID, 증빙 해시는 소문자 64자리입니다. 실제 키나 청구서 원문을 입력하지 않습니다. 제공자 요청·응답 ID가 표시되므로 화면과 터미널 기록을 공유하지 않습니다.
4. 미확정·과금 이상 시도마다 실제 USD를 입력합니다. 과금이 없다고 확인한 경우에만 `0`을 입력합니다. 복원 시에는 대조 시작 월부터 현재 서울 월까지 매달, 그리고 그보다 앞선 미확정·과금 이상 시도가 속한 달도 **누락액을 포함한 증빙 월 합계**를 입력합니다. 사용액이 없는 달도 포함합니다. 달러 기호나 쉼표 없이 소수점 이하 최대 9자리로 입력하며 임의로 반올림하지 않습니다.
5. 시도별 변경 금액과 월별 차액을 확인합니다. 예를 들어 대조 후 원장이 USD 3.00이고 증빙 월 합계가 USD 3.40이면 입력값은 `3.40`이며 별도 조정은 USD 0.40입니다. 기존 조정액은 합계에 이미 포함됩니다. 증빙 합계가 더 작거나 중복 여부가 불명확하면 원인을 확인합니다. 확실할 때만 `RECONCILE`을 입력합니다. 확인 전에는 Ctrl+C로 취소할 수 있습니다.
6. 성공하면 확인 ID가 출력됩니다. 다시 조회해 보류 상태를 확인합니다. 날짜나 원장 변경으로 거부되면 다시 조회하고, 연결이 끊겼다면 재입력 전에 적용 여부를 확인합니다. 학습 작업의 승인·재실행, 월 한도 변경, 외부 API 호출은 일어나지 않습니다.

복원과 무관한 미확정·과금 이상 시도에도 같은 명령을 사용할 수 있습니다. 이때는 백업 월과 월 합계 입력 없이 시도별 금액만 확인합니다. 승인한 기록은 수정·삭제할 수 없습니다. 같은 응답이 재전송되면 기존 판정을 유지합니다. 새 과금 이상이 생기면 이전 승인 이력을 남기고 새 예약을 다시 차단합니다. 표시된 마지막 이상 순번까지 대조하고 새 증빙으로 승인합니다. 증빙을 바꿔 같은 조정액을 재입력하지 않습니다. 복원 기간·승인 이력이나 여러 차례의 과금 이상이 저장된 DB는 이력 손실을 막기 위해 `0019_llm_budget`으로의 다운그레이드를 거부합니다.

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

구현 중과 로컬 리뷰 전에는 집중 명령으로 명시한 통합 테스트와 전체 정적/형식·단위 검증을 실행합니다. 대상은 `backend/` 기준의 `tests/integration/` 아래 파일 또는 pytest node ID입니다. 둘 이상의 대상을 공백으로 구분할 수 있으며, 대괄호 등이 포함된 node ID는 셸에서 인용합니다.

```bash
bash scripts/check-tests.sh tests/integration/test_learning_replay_storage.py
bash scripts/check-tests.sh 'tests/integration/test_learning_replay_storage.py::TestReplayRegistration'
```

집중 명령도 현재 작업 트리로 테스트 이미지를 빌드합니다. 대상 파일의 경로를 검사하고 이미지 안에서 선택 대상을 수집한 뒤 정적/형식 검사·전체 단위 테스트·선택한 통합 테스트를 실행합니다. 잘못된 경로·빈 선택·존재하지 않는 node ID는 실패이며 DB 시작 전에 중단합니다. 임의 pytest 옵션이나 변경 파일 기반 자동 선택은 제공하지 않습니다. 집중 성공은 HTTP/DB 중단·복구·백업/복원을 포함한 전체 성공이 아닙니다.

리뷰 수정사항은 관련 집중 검증으로 확인합니다. 일반 변경은 여기까지 통과하면 PR을 엽니다. [로컬 전체 검증이 필요한 변경](development-workflow.md#3-로컬-검증과-커밋)은 커밋·푸시 전에 다음 전체 명령도 실행합니다. 동일한 실행 입력으로 이미 통과했다면 로컬에서 반복하지 않습니다. 모든 PR은 병합 전에 최신 변경으로 이 명령을 실행한 CI의 성공을 확인합니다. 병합 후 `main` push에서도 전체 CI를 실행합니다.

```bash
bash scripts/check-runtime.sh
```

선행 작업 브랜치를 대상으로 한 PR에서는 `bash scripts/check-tests.sh --quick`으로 빌드·정적 검사·단위 테스트를 실행한 뒤 DB를 시작하지 않고 정리합니다. 로컬 집중 검증과 `main` 대상 PR의 전체 검증은 유지합니다. `--quick`에 통합 테스트 대상이나 `--full`을 함께 지정할 수 없습니다.

세 명령은 [공통 실행기](../scripts/check-tests.py)를 사용합니다. `.env.test`가 없으면 새 비밀값으로 생성하고, 전체는 `pla-test-runtime-...`, 집중은 `pla-test-focused-...`, 경량은 `pla-test-quick-...`이라는 실행별 Compose 프로젝트를 만듭니다. 테스트 DB 이름은 `pla_test_`로 제한하고 앱의 DB 연결 대상·프로젝트 전용 볼륨·loopback 포트·테스트용 export 경로/읽기 전용 mount·관리용 비밀번호 미전달을 확인한 후 시작합니다.

전체 검증에서 테스트 DB 최초 기동은 최대 60초, 중단 후 재기동은 최대 120초 기다립니다. 통합 테스트 직후 PostgreSQL이 5초 안에 종료되지 않으면 재시작 중 데이터 디렉터리 동기화가 길어질 수 있습니다. 테스트 전용 Compose의 DB 상태 확인은 2초 간격으로 최대 60회 실패를 허용합니다. 정상 상태가 확인되면 즉시 다음 단계로 진행합니다. 운영 Compose의 상태 확인 주기와 재시도 횟수는 유지합니다.

일반 통합 테스트의 `migrated_engine`은 같은 pytest 실행 안에서 실제 migration 결과를 재사용합니다. 각 테스트는 독립적인 엔진·Session·실제 commit을 사용하며, 종료 시 전체 테이블 데이터를 비우고 migration 직후의 초기 행·접수 순번·복구/게시 version·시퀀스 값을 같은 트랜잭션으로 복원합니다. 엔진은 테스트마다 정리하고 DB를 다른 실행과 공유하지 않습니다. 트리거·제약을 비활성화하거나 전체 테스트를 외부 rollback 트랜잭션 안에 묶지 않습니다.

일반 테스트는 같은 migration 기준 상태가 유지되는 동안 SQLAlchemy의 PostgreSQL dialect와 SQL 컴파일 결과를 재사용합니다. 연결 풀과 엔진은 테스트마다 새로 만들고 종료 시 정리합니다. 일반 테스트에서 `do_execute` 등 dialect에 붙는 이벤트를 등록했다면 종료 전에 제거해야 합니다. 남은 이벤트가 있으면 다음 테스트를 시작하지 않습니다.

DB 구조·`alembic_version` 또는 dialect 자체를 바꾸거나 실패 유도용 테이블·함수·트리거를 만드는 테스트에는 `@pytest.mark.fresh_database`를 명시합니다. 이 테스트는 독립된 dialect를 사용하며 시작/종료 시 스키마를 새로 준비하고, `migrated_engine`을 요청하면 실제 migration을 적용합니다. `migrated_engine` 없이 `database_engine`만 요청하는 빈 DB·이전 revision 테스트도 자동으로 독립 경로를 사용합니다. 이후 일반 테스트는 새 기준 상태와 빈 컴파일 캐시로 시작합니다.

일반 경로에서 예상하지 않은 테이블/열·제약·인덱스·함수·트리거·시퀀스 구조나 migration revision 변경, 미반환 연결·활성 트랜잭션, 데이터 초기화 오류가 발견되면 pytest를 종료 코드 1로 중단합니다. 초기화 실패 뒤 다음 테스트를 진행하지 않으며 연결을 강제 종료해서 통과시키지 않습니다. 구조 변경이 의도된 테스트라면 `fresh_database` 분류와 정리를 확인합니다. 정확한 검사 범위와 fixture는 [DB 준비 재사용 계약](testing-improvement-plan.md#52-구현한-준비-방식)을 따릅니다.

각 실행은 `.local/test-results/<프로젝트명>/`에 `summary.json`과 실행한 테스트의 `unit.xml`, `integration.xml`을 남깁니다. 경량 실행에는 `integration.xml`이 없습니다. 디렉터리는 현재 사용자 소유의 `0700`, 요약과 완료된 JUnit 파일은 `0600`입니다. 요약에는 기준 revision·미커밋 변경 여부·전체/집중/경량 구분·선택 대상·호스트 Python 버전·단계별 단조 시계 소요 시간/종료 코드와 JUnit의 선택된 case 수·통과/실패/오류/skip 수를 기록합니다. pytest의 전체 수집에서 제외한 case 수는 터미널 요약을 참고하며 JUnit의 `tests`를 전체 수집 수로 읽지 않습니다. 이미지 캐시의 실제 적중/설치 로그는 Docker build 출력에서 확인합니다. 상세 결과는 Git 추적 대상이 아니며 환경 설정 전체를 기록하지 않습니다.

pytest 출력에는 느린 준비/본문/정리 단계 10개가 표시됩니다. 실패한 단계의 시간과 종료 코드를 보존하고 이후 검증은 실행하지 않습니다. SIGINT/SIGTERM 중단 시 자식 명령에 SIGINT를 전달해 종료/정리를 기다린 뒤 소유 프로젝트를 정리하며, 각각 130/143으로 종료합니다. 정리만 실패해도 성공으로 보고하지 않습니다. 강제 종료(SIGKILL), Docker/호스트 자체 장애에서는 자동 정리를 보장하지 못하므로 출력된 프로젝트 ID와 Docker 상태를 확인합니다.

전체 검증 범위는 다음과 같습니다.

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
- 앱 중지·전체 custom dump·재개 후 기존 세션 유지, 새 프로젝트 복원, 실제 TTY 비밀번호 재설정으로 복원 세션만 무효화, 원본 DB 보존
- 응답·시도·정정 승인/결과·Claim 학습 승인·비용 이력의 복원 전후 대조, 작업 재개와 replay 후에도 비용 확인 전 신규 예약 차단, 가상 증빙으로 미확정 시도와 월 조정액을 한 번만 반영
- 잘린 백업의 복원 실패·전체 트랜잭션 rollback·격리 DB 중지와 원본 접근 유지

성공·실패와 관계없이 스크립트가 만든 프로젝트의 컨테이너·네트워크·볼륨만 정리합니다. 복원 검증이 만든 격리 프로젝트와 가짜 백업도 정리하고 기존 백업은 보존합니다. 빌드 이미지와 로컬 `.env.test`는 남깁니다. 통합 테스트는 해당 격리 DB의 `public` 스키마 또는 전체 테이블 데이터를 초기화하므로 개인 데이터를 담은 DB에 직접 실행하지 않습니다. 실제 Vault·LLM 키·유료 호출은 사용하지 않습니다.

Playwright와 Chromium은 `test` 이미지에만 설치합니다. 최초 검증 빌드는 Debian OS 라이브러리와 Playwright 배포 브라우저를 추가 다운로드하며 호스트에는 설치하지 않습니다. 브라우저 테스트는 격리 DB와 가짜 비밀번호를 사용하고 컨테이너 내부 임시 loopback 서버에서 실제 React 빌드를 검증합니다. trace·스크린샷·영상·쿠키 저장 파일은 생성하지 않습니다.

개발 의존성·OS/Chromium은 소스와 독립적인 `test-deps` 단계에서 설치하고, `test` 단계는 운영 이미지와 동일한 앱·migration·프론트엔드 결과를 복사합니다. 소스 수정만으로 설치 캐시를 무효화하지 않으며 관련 잠금·기반 이미지가 바뀌면 다시 설치합니다. 운영 이미지에는 테스트 도구를 포함하지 않습니다. CI 실행 간 캐시 저장/복원은 아직 도입하지 않았습니다. 도입 범위와 DB 재사용의 격리 검증 조건은 [테스트 개선 계획](testing-improvement-plan.md)을 따릅니다.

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

2026-12-03 `0008_quiz_items`에서 슬롯·비공개 문항·전체 Claim 근거와 제약을 추가했습니다. 배포 시 기존 절차대로 백업 후 명시적 migration이 필요하며 테이블 생성이 문항 공개를 시작하지 않습니다. 저장 함수는 원래 지식 버전과 입력 일치, 현재 token/lease·복구 epoch·날짜, 충돌 시 원본 보존을 검사합니다. 전체 입력 Claim은 인용 여부와 무관하게 보존합니다. 현재 import와 복원 준비는 이 비공개 원본을 변경하지 않으며 공개·현재 게이트·무효화/replay 연결은 후속 범위입니다.

4-C-3 구현 검증 당시 전체 `bash scripts/check-runtime.sh`를 종료 코드 0으로 완료했습니다. 단위 500개·PostgreSQL 통합 453개와 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP/DB 복구·실제 백업/격리 복원·컨테이너 재생성·TTY 복원 준비/재설정·잘린 복원 rollback을 통과했습니다. 집중 241개에는 문항/전체 근거 보존·동시/중복 쓰기·오래된 실행 거부·저장 후 자정/lease 만료의 원자적 rollback·JSON null/숫자 식별자 거부를 포함합니다. 실제 dump에서 문항 ID·정답·학습 파라미터·근거가 복원되며 새 FULL과 복원 준비 뒤에도 원본이 유지됨을 확인했습니다.

리뷰 보완으로 0007 스키마에 실제 실행 중인 기존 세션·작업을 만든 뒤 0008 migration 전후 보존을 비교하도록 migration 테스트를 강화했습니다. 보완 후 관련 집중 테스트 241개는 통과했습니다. 전체 기반 검증을 다시 실행했으나 단위 500개와 정적/형식 검사 통과 뒤 통합 테스트 도중 프로세스가 종료 코드 143으로 끝났고 pytest 요약을 얻지 못했습니다. 따라서 보완 후 전체 기반 검증은 완료로 기록하지 않습니다. 테스트 프로젝트·볼륨은 정리했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 이번 작업에서 변경하거나 실행하지 않았습니다.

### 답변 원본·접수 순번 저장 검증

2026-12-04 `0009_quiz_responses`에서 답변 원본과 전역 접수 순번의 저장 기반을 추가했습니다. 기존 운영 업데이트 절차대로 백업 후 명시적 migration이 필요합니다. 내부 저장/조회만 제공하며 HTTP 제출·채점 결과·학습 이벤트는 후속 연결입니다. 기존 답변의 내용·확신도·접수 시각/순번·당시 문항/전체 Claim/학습 파라미터를 덮어쓰지 않습니다. 복원 준비와 새 FULL도 이미 수락된 원본과 다음 접수 순번을 보존합니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 0으로 완료했습니다. 단위 523개·PostgreSQL 통합 484개, 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP·DB 중단 후 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 통과했습니다. 신규 검증은 답변 정규화·bool/불필요 필드 거부·원본 모델 재검증, MCQ/주관식 원본과 전체 입력 보존·동일 키 재전송·상충/중복 거부·접수 순번 경쟁과 rollback·자정/복원 보류/무효화 경계·DB 제약·migration 보존을 포함합니다. 실제 백업에는 수락된 가짜 답변 이력을 넣어 ID·답변·확신도·순번과 snapshot 복원을 확인했습니다.

초기 집중 검증에서 우회 생성된 모델의 bool이 JSON 직렬화로 숫자가 되어 재검증을 통과하는 문제를 찾아, 원래 Python 필드 타입을 보존해 다시 검증하도록 수정했습니다. 별도 집중 재실행은 종료 코드 143으로 중단됐고 원인은 확정하지 못했습니다. 이후 바깥 TTY를 전달한 전체 실행은 기존 관리자 숨김 입력 테스트 한 건이 시간 초과했고 나머지 통합 483개는 통과했습니다. 최종 실행은 표준 입력을 `/dev/null`로 연결하고 출력을 로그 파일로 저장해 바깥 TTY가 컨테이너에 전달되지 않게 했으며, 같은 코드의 해당 TTY 테스트를 포함한 전체 검증을 통과했습니다. 테스트 프로젝트·볼륨은 정리했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 이번 변경에서 실행하거나 수정하지 않았습니다.

리뷰 보완에서 dict 내부의 기존 답변 모델도 재검증하도록 수정했습니다. 바깥 입력이 dict/제출 모델인 경우 모두 빈 답변·4,001자·NUL·잘못된 보기 ID를 거부하며 정규화가 원래 모델을 변경하지 않음을 회귀 테스트로 확인했습니다. 순번 경쟁 테스트는 두 번째 요청이 실제 PostgreSQL 잠금에서 대기하는 것을 확인한 뒤 첫 요청을 commit하도록 강화했습니다. 이 보완을 포함한 최종 전체 기반 검증을 종료 코드 0으로 다시 완료했습니다.

### 주관식 채점 작업 등록·복원 보류 검증

2026-12-04 `0010_grading_jobs`에서 주관식 채점 작업 테이블과 상태·token/lease·복구 epoch 제약을 추가했습니다. 배포 시 기존 절차대로 백업 후 명시적 migration이 필요합니다. migration은 기존 답변에 작업을 seed하지 않습니다. 주관식 답변과 채점 작업을 함께 등록하는 내부 함수와 읽기 전용 조회를 제공하며, 외부 호출·실행기·비용/시도·채점 결과·학습 이벤트·HTTP/UI·재개 명령은 후속 범위입니다. `prepare-restore`는 미완료 채점 작업도 같은 트랜잭션에서 보류하고 기존 입력·상태·backoff를 보존하며 token/lease를 해제합니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 0으로 완료했습니다. 단위 532개·PostgreSQL 통합 528개와 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 통과했습니다. 주관식 원본/작업/전체 Claim 입력 보존, 중복·동시 등록과 기존 작업의 상태/설정/backoff 보존, 설정/저장/commit/자정 실패의 전체 rollback, 실제 잠금 대기 후 등록/복원 경쟁, DB UNIQUE/FK/상태 제약과 migration의 기존 답변 이력 보존을 확인했습니다. 새 migration의 CHECK 4개가 모델과 일치하는 것도 확인했습니다.

실제 백업 fixture에 주관식 답변과 실행 중 채점 작업을 포함해 요청·논리 request ID·rubric/근거·응답/작업 ID와 backoff 복원을 검사했습니다. 복원 준비 후 이전 RUNNING 상태와 동일한 전역 epoch를 보존하고 token/lease가 지워지며, 새 FULL 뒤에도 작업과 원본이 보존되는 것을 확인했습니다. 초기 집중 검증은 133개 통과·1개 실패였고, Claim 순서를 생성 계획과 같다고 가정한 테스트를 저장된 답변 snapshot의 순서/전체 내용 보존 검사로 수정한 뒤 최종 전체 검증을 통과했습니다. 테스트 프로젝트·볼륨은 정리했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 실행하거나 수정하지 않았습니다.

### 불변 채점 결과 저장 검증

2026-12-05 `0011_grading_outcomes`에서 응답당 불변 결과와 상태·점수/미채점·채점 version·JSON 제약을 추가했습니다. 기존 답변을 자동 채점하거나 결과를 seed하지 않습니다. 내부 함수가 MCQ 답변/결과와 주관식 결과/작업 종료를 각각 같은 트랜잭션에 저장합니다. 배포 시에는 기존 절차대로 백업 후 명시적 migration이 필요합니다. 학습 이벤트·replay·실행기·비용/시도 원장·현재 지식 import의 무효화 연결·HTTP/UI는 후속 범위입니다.

최종 `bash scripts/check-runtime.sh`를 종료 코드 0으로 완료했습니다. 단위 541개·PostgreSQL 통합 573개와 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 통과했습니다. 새 migration의 CHECK 6개가 모델과 일치하며 문서 로컬 링크·새 설계 절 링크와 공백 검사도 통과했습니다.

MCQ 답변/점수/접수 순번의 원자성·중복/동시 제출, 원래 rubric과 typed 결과 객체 재검증, 같은 실행의 재전송/상충 결과, 오래된 token·만료 lease·복구 epoch·영구 무효화 거부, 결과 삽입/작업 종료/commit 실패의 전체 rollback을 확인했습니다. UNCERTAIN/FAILED/SKIPPED_BUDGET/INVALIDATED는 점수 NULL을 유지하며, 날짜 변경·scope 비활성화·재계산 대기만으로 이미 수락한 답변의 정상 채점을 막지 않습니다. 기존 답변/작업을 담은 migration은 원본을 보존하고 새 결과 테이블을 빈 상태로 추가합니다.

실제 백업 fixture에는 확정된 MCQ 0점 결과와 실행 중인 주관식 작업을 함께 넣었습니다. 재생성·격리 복원·복원 준비·새 FULL 이후에도 원본/순번과 확정 점수/feedback/결과 JSON을 보존하고 미완료 작업만 보류하는 것을 확인했습니다. 초기 집중 검증에서 이전 스키마에 새 결과 테이블이 있다고 가정한 기존 migration 테스트 1개가 실패했으며, 비교 대상을 수정한 뒤 최종 전체 검증을 통과했습니다. 테스트 프로젝트·볼륨은 정리했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았습니다.

### 학습 이벤트와 원본 version 저장 검증

2026-12-05 `0012_learning_events`에서 GRADED/EXCLUDED 불변 이벤트와 전역 원본/게시 version을 추가했습니다. 새 테이블은 빈 상태이며 기존 결과를 이벤트로 자동 보충하지 않습니다. MCQ 답변/결과/이벤트와 주관식 결과/작업 종료/이벤트를 원자적으로 등록하고 새 이벤트만 source version 증가·재계산 필요를 기록합니다. 배포 시 백업 후 명시적 migration이 필요합니다. 실제 replay 작업/실행기·projection 게시·재개 명령·import 의존성·HTTP/UI는 후속 범위입니다.

최종 `bash scripts/check-runtime.sh`를 종료 코드 0으로 완료했습니다. 단위 541개·PostgreSQL 통합 615개와 프론트엔드 타입/린트/빌드·Python 정적/형식 검사·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 통과했습니다. 모델과 migration의 이벤트 CHECK 5개·version CHECK 1개, 문서 로컬 링크·새 설계 절 링크·공백도 확인했습니다.

원래 수락 시각·접수 순서·난도/Recipe/전체 파라미터 보존, 같은 이벤트의 ID/version 유지와 누락 이벤트 자동 backfill 거부, 미채점 NULL·별도 제외 이력, 응답/결과/이벤트/version/작업 종료 실패의 전체 rollback을 확인했습니다. 실제 PostgreSQL 잠금 대기를 확인해 중복 저장·결과 확정 선행 복원·복원/무효화/token 교체 선행의 늦은 결과 거부를 검증했습니다. 원본/게시 version 불일치 출제 차단·version 상한·DB UNIQUE/CHECK와 기존 이력의 migration 보존도 포함합니다.

실제 백업 fixture에는 확정 MCQ 결과의 학습 이벤트와 원본/게시 version·재계산 필요 표시를 추가했습니다. 재생성·격리 복원·복원 준비·새 FULL 이후 이벤트 전체 입력과 두 version을 보존했습니다. 이벤트는 재계산 입력이며 이번 검증이 숙련도/복습 일정의 실제 게시 완료를 뜻하지 않습니다.

초기 집중 검증은 175개 통과·1개 실패였습니다. 손상 fixture의 정수 1→bool True가 ORM 동등성 비교에서 변경으로 인식되지 않아 명시적 UPDATE로 보완했고, 보완한 집중 검증 40개를 통과했습니다. 첫 전체 실행의 백업 스크립트 문자열 줄 길이 2건과 다음 전체 실행의 기존 migration 기대값 누락(단위 541개 통과·통합 614개 통과/1개 실패)을 수정했습니다. 해당 migration 단독 재검증은 통과했으며, 분리 실행한 백업 검증은 전용 runtime 프로젝트 보호 조건으로 실행되지 않았습니다. 보호 조건을 유지한 정식 경로의 최종 전체 검증을 통과했고 테스트 프로젝트·볼륨을 정리했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았습니다.

### 재계산 작업 등록과 복원 보류 검증

2026-12-05 `0013_learning_replay`에서 단일 미완료 replay 작업과 target/token/lease/backoff·복구 상태를 저장하는 빈 테이블을 추가했습니다. 기존 이벤트의 작업을 자동 seed하지 않습니다. 새 이벤트와 source version·작업 등록은 같은 트랜잭션에 저장하며, 기존 미완료 작업은 갱신하지 않고 전역 최신 source version으로 후속 필요를 기록합니다. 배포 시에는 기존 절차대로 백업 후 명시적 migration이 필요합니다.

집중 검증 107개와 최종 `bash scripts/check-runtime.sh`를 통과했습니다. 전체 검증은 종료 코드 0이며 단위 544개·PostgreSQL 통합 651개와 Python 정적/형식·호스트 Python 3.10 호환 검사·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 변경 없는 프론트엔드 빌드는 캐시를 재사용했습니다. migration/model 일치, 단일 미완료 작업의 partial UNIQUE와 CHECK 5개도 확인했습니다.

중복·동시 제출의 동일 작업 재사용과 실제 PostgreSQL 잠금 대기, QUEUED/RUNNING/RETRY_WAIT/BLOCKED_BY_RECOVERY에서 새 이벤트가 기존 target/token/lease/backoff를 바꾸지 않는 조건을 검증했습니다. 등록/날짜 경계/commit 실패 시 답변·결과·이벤트·version·작업 전체 rollback, 누락 작업의 자동 backfill 거부, 최종 작업 이력 보존과 새 이벤트의 별도 작업 등록, epoch/보류 상태/미래 target 불일치 거부도 확인했습니다. 복원 준비는 미완료 작업만 보류하며 최초 이전 상태·target/backoff를 보존하고 token/lease를 무효화합니다. 반복 복원과 복원 실패의 원자성, 기존 이벤트를 보존하는 migration도 포함합니다.

실제 백업 fixture에는 학습 이벤트와 RUNNING replay 작업의 고정 target·token/lease·미래 backoff를 함께 넣었습니다. 재생성·격리 복원에서 전체 작업을 보존하고 복원 준비 후에는 동일한 전역 epoch로 보류되며, 새 FULL 뒤에도 작업/이력이 보존됨을 확인했습니다. 테스트 프로젝트·볼륨은 정리했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았습니다. 작업 점유·실제 계산·projection 저장/게시·재개 명령·퀴즈 API/UI는 후속 범위입니다.

### 테스트 실행기와 이미지 캐시 검증

2026-12-05 `scripts/check-tests.py`에 전체·집중 검증의 공통 실행을 구현하고 기존 전체 셸 진입점과 새 집중 진입점을 연결했습니다. DB fixture·초기화·migration별 통합 검증과 CI workflow의 범위는 변경하지 않았습니다. 호스트 Python 3.10.12에서 실행하며 앱과 pytest는 기존 Python 3.14 이미지에서 실행합니다. 실행 당시 기준 revision은 `6815aea`이며 미커밋 실행 코드·테스트 변경을 포함했고, 전체 검증 이후에는 검증 기록 문서만 갱신했습니다.

최종 `bash scripts/check-runtime.sh`는 총 784.011초, 종료 코드 0이며 단위 580개·통합 651개가 실패·오류·skip 없이 통과했습니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 복구·비루트/읽기 전용 export·컨테이너 재생성·실제 백업/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 기존 통합 case 수는 유지하고 실행기 단위 36개를 추가했습니다. 새 집중 명령은 전체 단위 580개와 지정 replay 통합 36개를 총 58.124초에 통과했으며 HTTP/DB 복구·백업/복원을 실행한 것으로 표시하지 않았습니다.

| 최종 전체 실행 단계 | 소요 시간 |
|---|---|
| 설정/메타데이터 확인 | 0.054초 |
| 빌드 | 0.605초, 설치/프론트엔드 캐시 재사용 |
| 정적/형식 | 2.279초 |
| 전체 단위 테스트 명령 | 5.314초, pytest 자체 3.09초 |
| 테스트 DB 시작 | 2.793초 |
| 전체 통합 테스트 명령 | 717.782초, pytest 자체 714.16초 |
| 앱 시작·HTTP·실행 계약 | 7.907초 |
| DB 중단/재연결 | 7.278초 |
| 재생성·백업/격리 복원 | 38.681초 |
| 소유 리소스 정리 | 1.317초 |

실행기 단위 검증은 잘못된 대상·경로 탈출 거부, 운영/외부 DB 설정·공유 볼륨·비밀값 전달 거부, 실패 코드/중단 보존·정리 실패·결과 파일을 포함합니다. SIGINT/SIGTERM 테스트는 실제 Python 자식 프로세스의 신호 처리 종료 뒤 정리 순서를 확인했습니다. 별도 실제 Docker 진단에서는 존재하지 않는 node ID가 종료 코드 4로 DB 시작 전에 거부됐고, 통합 실행 중 SIGTERM은 143을 반환했습니다. 두 실행의 소유 컨테이너(중지 상태 포함)·볼륨·네트워크가 남지 않았습니다. unknown node 진단의 초기 기대값 5는 실제 pytest 오류 코드 4로 보완했으며 실행기의 반환 코드를 변경하지 않았습니다.

임시 빌드 컨텍스트에서 앱 소스만 변경한 빌드는 설치 단계 CACHED를 확인했고, 개발 잠금 입력 변경은 설치를 다시 수행했습니다. 이 진단은 실제 저장소 소스나 잠금 파일을 수정하지 않았습니다. 운영 이미지에는 pytest·Ruff·Playwright·Chromium이 없고 테스트 이미지에는 도구·갱신된 런타임 소스가 함께 있는 것을 확인했습니다. 상세 시간과 조건은 [개선 계획의 PR 1 결과](testing-improvement-plan.md#44-pr-1-로컬-구현검증-결과)를 따릅니다. 캐시가 없는 CI까지 같은 시간이 된다고 주장하지 않습니다.

첫 집중 실행은 새 테스트의 미사용 import 2건·긴 문자열 3건으로 정적 검사에서 중단됐으며 수정한 최종 코드로 집중·전체 실행을 통과했습니다. 테스트 프로젝트·볼륨은 정리했고 비공개 결과 파일과 빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았습니다. 통합 테스트의 DB 준비 재사용은 후속 PR이며, 이 실행의 통합 시간 차이를 해당 최적화의 성과로 해석하지 않습니다. 원격 CI는 PR 게시 후 별도로 확인합니다.

### 통합 DB 준비 재사용 검증

2026-12-05 기준 revision `9a8d5f5` 위의 미커밋 변경에서 일반 테스트의 실제 migration 기준 상태 재사용과 테스트별 데이터 초기화를 구현했습니다. 구조/revision 변경은 `fresh_database` 또는 기존 raw `database_engine` 경로에서 스키마를 새로 준비하며, 준비/정리 실패는 pytest를 중단합니다. 앱 코드·운영 migration·의존성 잠금·CI 검증 범위는 변경하지 않았습니다.

같은 대표 75개와 전체 단위 580개를 변경 전후에 집중 실행했습니다. 같은 WSL/Python 3.10.12 호스트와 Python 3.14/PostgreSQL 18 이미지에서 설치/프론트엔드 캐시를 재사용했습니다. 통합 pytest는 80.38→21.75초, 통합 명령 단계는 82.599→24.237초, 집중 명령 전체는 100.218→40.001초였습니다. 약 73%의 pytest 시간 감소는 이 단일 로컬 비교이며 CI나 모든 테스트 집합의 단축률을 보장하지 않습니다. 최종 전체 실행은 다음과 같습니다.

| 최종 전체 실행 단계 | 소요 시간 |
|---|---|
| 설정/메타데이터 확인 | 0.042초 |
| 빌드 | 0.775초, 설치/프론트엔드 캐시 재사용 |
| 정적/형식 | 2.352초 |
| 전체 단위 테스트 명령 | 5.256초, 580개 통과 |
| 테스트 DB 시작 | 2.783초 |
| 전체 통합 테스트 명령 | 216.007초, 669개 통과·pytest 자체 211.69초 |
| 앱 시작·HTTP·실행 계약 | 7.863초 |
| DB 중단/재연결 | 28.724초 |
| 재생성·백업/격리 복원 | 37.386초 |
| 소유 리소스 정리 | 1.317초 |

`bash scripts/check-runtime.sh`는 총 302.507초, 종료 코드 0이며 실패·오류·skip·경고가 없었습니다. 기존 통합 node ID 651개를 모두 유지하고 격리 검증 18개를 추가했습니다. 수정한 기존 테스트의 본문/assertion을 보존했고 실제 commit·별도 연결의 가시성·잠금 경쟁·불변 트리거·DB 제약 검증이 계속 통과했습니다. HTTP·DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback도 포함합니다.

새 격리 테스트는 전체 원본/이력·기술용 초기 행·version/접수 순번·JSON·시퀀스 기준 복원, 일반/독립 경로 전환, 미표시 구조/revision 변경과 활성 연결 거부, migration/초기화/commit 실패 후 다음 테스트 거부를 확인했습니다. 별도 실제 pytest 진단에서 일반 테스트의 미표시 DDL이 종료 코드 1을 유발하고 다음 테스트를 시작하지 않았습니다. 초기 집중 실행의 SQL parameter·정렬/초기 행 복원 오류를 보완한 경위는 [개선 계획 결과](testing-improvement-plan.md#54-pr-2-로컬-구현검증-결과)에 기록했습니다.

검사는 현재 `public` 스키마 계약을 대상으로 하며 임의의 확장·다른 schema·역할/서버 설정을 복제하지 않습니다. 새 migration이 구조나 초기 데이터를 추가하면 격리 계약과 검증도 함께 갱신합니다. 테스트 프로젝트·볼륨은 정리했고 비공개 결과와 빌드 캐시는 남겼습니다. 최종 전체 실행 후에는 검증 기록 문서만 수정했습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았으며 원격 CI는 PR 게시 후 별도로 확인합니다.

### 학습 계산 결과 저장 검증

2026-12-05 `0014_learning_projection`에 `learning_unit_states`·`recipe_states`를 추가했습니다. 기존 Learning Unit/Recipe의 FK/PK와 대상 source version·알고리즘 version, 숙련도·복습 일정·결과 수·최근 고확신 오답 집계와 Recipe 보정/유효 응답 수를 저장합니다. migration은 빈 테이블만 추가하고 기존 답변·이벤트를 계산하거나 게시/복구 상태를 변경하지 않습니다. 배포 시 기존 절차대로 백업 후 명시적 migration이 필요합니다.

내부 `replace_learning_projection`은 불변 계산 결과와 기존 identity·타입/범위/시각을 재검증하고 전역 잠금 아래 대상 source version·재계산 필요 표시를 확인합니다. 두 테이블 전체를 같은 루트 트랜잭션에서 교체하며 빈 결과는 이전 효과를 제거합니다. `get_learning_unit_state`·`get_recipe_state`는 저장된 값만 조회합니다. 이 함수들은 최신 상태 게시나 출제 허가를 제공하지 않습니다. 지식 head·replay token/lease·epoch와 일관된 입력/계산·최종 게시·API/UI는 후속 범위이며 기존 보류 플래그를 수동 해제하지 않습니다.

집중 명령은 단위 624개·새 저장 통합 39개를 통과했습니다. 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 326.683초이며 단위 624개·PostgreSQL 통합 708개가 실패·오류·skip 없이 통과했습니다. 기준 revision `f87430e` 위의 미커밋 실행 코드로 검증했고 이후에는 문서만 갱신했습니다. Python 정적/형식·호스트 Python 3.10 호환 검사·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 통합 pytest는 233.45초, 통합 명령 단계는 238.110초였습니다.

불변 계산 결과의 정확한 필드 보존, 전체/일부/빈 결과 교체와 원본 이력 보존, 실제 제어 행 잠금 대기 후 오래된 source 거부, 별도 연결에서 commit 전 기존 결과 전체가 보이는 조건, DELETE/INSERT/commit 실패의 전체 rollback을 확인했습니다. bool/문자열 수치·NaN/Inf·잘못된 복습 시각·중복 identity와 미flush 상태/identity 변경을 거부하며 FK/PK·수량·범위·version 제약과 기존 이력을 보존하는 migration/실패 rollback을 검증했습니다. 모델과 migration의 새 CHECK 12개 정의도 일치합니다.

실제 백업 fixture에는 확정 이벤트로 계산한 단위/Recipe 결과를 명시적으로 포함했습니다. 재생성·격리 복원에서 숙련도·복습/집계·Recipe 보정을 확인하고 복원 준비·새 FULL 뒤 전체 값이 그대로 보존되는 것을 검사했습니다. 해당 값은 미게시 상태이며 복원·재시작·새 FULL이 학습 상태를 최신으로 확정하지 않습니다.

첫 집중 명령은 잘못 지정한 node ID 때문에 DB 시작 전 종료 코드 4로 중단됐습니다. 이후 단위 검증에서 타입 기반 직렬화가 bool을 숫자로 변환해 경계 5개를 통과시키는 오류를 발견했고 원래 타입을 보존한 JSON 재검증으로 보완했습니다. 이어 집중 통합은 39개 통과·복원 테스트 1개 실패였으며 테스트의 기존 복원 함수 인자 사용을 바로잡았습니다. 보완한 집중 검증과 최종 전체 검증은 모두 통과했습니다. 테스트 프로젝트·볼륨은 정리했고 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 실행하거나 변경하지 않았습니다. 운영 배포·replay 최종 게시와 원격 CI는 별도 범위입니다.

### replay 점유와 계산 입력 확보 검증

2026-12-05 기존 replay 작업에 점유·lease 갱신/반납과 입력 snapshot 읽기를 연결했습니다. 새 migration·설정/의존성은 없습니다. 같은 루트 트랜잭션의 control→job 잠금과 DB 시각으로 target/token/epoch·60초 lease를 확인하며 대기 시각·최종 이력·원본/게시 version·복구 보류를 보존합니다. 소유권을 잃거나 만료된 실행은 갱신/반납할 수 없습니다.

입력 읽기는 별도 PostgreSQL 연결의 REPEATABLE READ·READ ONLY 트랜잭션을 사용합니다. 기존 이벤트 검증을 재사용하고 저장된 observation 자체도 엄격히 재검증합니다. 원본 응답/결과·version 연속성·identity·당시 알고리즘/파라미터와 제외 이력을 대조해 응답당 하나의 입력을 원래 접수 순서로 반환합니다. 미채점 NULL과 과거 입력을 보존하며 누락·손상 데이터를 현재 설정이나 0점으로 보충하지 않습니다. 성공/오류 모두 연결을 닫고 ORM 객체를 반환하지 않습니다.

snapshot은 그 시점의 일관성을 제공하며 읽는 동안 새 이벤트/head·소유권이 바뀔 수 있습니다. 이후 새 트랜잭션의 최종 게시가 현재 source/head·token/lease/epoch와 지식 효력을 다시 검사해야 합니다. 앱 기동·GET·새 FULL·복원만으로 자동 점유/계산/재개하지 않으며 실제 계산 실행·최종 게시·실패 분류·작업 재개 CLI·API/UI는 후속 범위입니다. 실행·운영 명령을 새로 추가하지 않았습니다.

최종 집중 명령은 전체 단위 627개·새 통합 45개를 통과했습니다. 앞선 기존 replay 등록/복원과 새 실행 경계의 집중 78개와 미채점 제외 단독 사례도 통과했습니다. 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 330.971초이며 단위 627개·PostgreSQL 통합 753개가 실패·오류·skip 없이 통과했습니다. 기준 revision `d358c94` 위의 미커밋 실행 코드로 검증했으며 이후에는 기록 문서만 갱신했습니다. 통합 pytest는 237.72초, 통합 명령 단계는 242.459초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback도 포함합니다.

두 점유자가 실제 control 잠금에서 대기한 뒤 선행 commit/rollback을 관찰하는 조건, 만료 RUNNING의 새 token/최신 target 회수와 대기/최종 작업 보존을 확인했습니다. 갱신/반납의 token/target/epoch·기존 lease 검사와 DML/commit/기한 초과의 전체 rollback, 복원 준비·새 FULL 뒤 실행 보류도 검증했습니다. 쓰기는 명시적 루트 트랜잭션을 요구합니다.

입력 읽기 중 다른 연결이 EXCLUDED나 새 head를 실제 commit해도 기존 target·원본·제외를 섞지 않는 것을 확인했습니다. 같은 오래된 ticket으로 새 읽기는 변경을 거부합니다. 별도 오류 주입은 READ ONLY 상태에서 SQLSTATE 25006으로 쓰기를 차단하고 원본/작업을 보존했습니다. 성공/실패 뒤 연결 미반환이 없고 미채점 제외는 NULL과 원래 순번을 유지하며 같은 응답의 GRADED/EXCLUDED는 입력 하나로 결합됩니다. 일시적인 scope 차단/비활성화로 과거 학습 입력을 제거하지 않는 것도 확인했습니다.

숫자 1과 bool True의 Python 동등 비교만으로 손상 이벤트를 놓치지 않도록 원본 응답과 대조한 뒤 저장 observation 자체를 엄격히 재검증합니다. 해당 손상 재현 테스트만 `fresh_database` 경로에서 사용자 트리거를 비활성화해 가짜 손상 데이터를 넣으며 테스트 종료 뒤 독립 스키마를 폐기합니다. 일반 초기화·실행 코드는 보호 트리거를 비활성화하지 않습니다. 초기 정적 검사에서 줄 길이/import를 보완했고, 손상 사례를 추가한 뒤 집중 명령이 import 누락으로 정적 단계에서 한 번 중단돼 이를 수정했습니다. 최종 집중·전체 검증은 모두 통과했습니다.

테스트 프로젝트·볼륨은 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 실행하거나 변경하지 않았습니다. 새 migration이 없어 이 변경만을 위한 추가 스키마 적용은 필요하지 않습니다. 실제 계산 실행·최종 게시와 운영 배포·원격 CI는 별도 범위입니다.

### replay 계산과 최종 게시 검증

2026-12-05 내부 replay 서비스에 전체 계산과 최종 게시를 연결했습니다. `calculate_learning_replay`는 읽기 snapshot의 연결을 반환한 다음 CPU 계산을 수행합니다. `publish_learning_replay`는 별도 루트 트랜잭션에서 최신 source/head·현재 근거·실행 token/lease/epoch를 확인하고 단위/Recipe 전체 교체·게시 version·필요 표시 해제·작업 SUCCEEDED를 함께 반영합니다. 기존 원본·접수 순번·작업 일정과 전역 복구 보류를 보존합니다. 잠금과 오류의 상세 계약은 [설계](design/quiz-and-learning.md#313-replay-계산과-최종-게시의-구현-계약)를 따릅니다.

새 migration·설정·명령·외부 호출은 없습니다. 자동 실행기·실패 분류·복구 재개 CLI·import의 문항 무효화/EXCLUDED 연결·API/UI는 후속 범위입니다. 현재 지식이 변경되거나 판정할 수 없으면 이 서비스는 게시만 보류하며 기존 projection·점수를 지우거나 자체적으로 제외 이벤트를 만들지 않습니다. scope의 일시적인 차단·비활성화·단순 근거 만료는 과거 효과를 철회하지 않습니다. 게시 성공을 현재 신규 출제 허가나 전역 복원 재개 승인으로 사용하지 않습니다.

관련 저장·점유를 포함한 집중 검증은 단위 627개·통합 118개를 통과했습니다. 이후 동시 게시·복수 근거 사례를 보강했고 마지막 복수 근거 단독 검증도 통과했습니다. 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 350.067초이며 단위 627개·PostgreSQL 통합 789개가 실패·오류·skip 없이 통과했습니다. 새 게시 통합 테스트는 36개입니다. 기준 revision `d219709` 위의 미커밋 실행 코드로 검증했고 이후에는 문서만 갱신했습니다. 통합 pytest는 252.25초, 통합 명령 단계는 257.975초였습니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback도 포함합니다.

CPU 계산 시작 전에 연결이 반환되고 DB 쓰기가 없는 조건, 전체/빈 결과 게시와 원본·작업 일정 보존, 새 제외/source 및 새 FULL/head에 대한 오래된 결과 거부를 확인했습니다. 동일 내용의 새 검증 revision은 허용하고 내용 변경·핵심 Claim 제거·검증 철회·차단·학습 선언 철회·고정 근거 손상은 기존 값을 보존하며 게시를 보류합니다. 두 핵심 Claim이 정상일 때의 성공과 두 번째 Claim만 철회된 경우의 보류를 함께 확인했습니다.

만료/교체 token·target·epoch·복원 보류·최종 작업의 게시 거부와 잘못 짝지은 빈 projection·미flush 변경 거부도 검증했습니다. 두 상태 테이블의 DELETE/INSERT·게시 version·작업 종료·commit·DML 후 lease 만료에 오류를 주입해 모든 상태가 rollback되는 것을 확인했습니다. 실제 control 잠금 대기 중 앞선 제외 commit을 관찰하며, import·새 Vault/scope 등록·다른 게시자가 실제 DB 잠금에서 기다린 뒤 정상 수렴합니다. 동시 게시자는 한 실행만 성공합니다.

실제 백업 fixture는 내부 서비스로 source=1의 결과를 게시한 뒤 과거 MCQ를 영구 제외하여 source=2의 새 replay를 등록·점유합니다. 같은 백업에 게시된 결과·SUCCEEDED 이력과 RUNNING 작업을 함께 담으며 원래 점수·응답·GRADED 이력도 보존합니다. 재생성·격리 복원에서 `published_source_version=1`의 값과 완료 작업의 해제된 token/lease, 실행 중 작업의 target=2·token/lease·다음 실행 시각을 확인합니다. 복원 준비를 두 번 실행해도 완료 작업은 그대로 남고 미완료 작업만 BLOCKED_BY_RECOVERY가 되며 token/lease가 해제되고 target·재시도 시각을 보존하는지 명시적으로 검사합니다. 새 FULL 뒤에도 원본/게시 값·완료 이력·보류 작업과 전역 복구·재계산 보류를 유지합니다. 새로운 자동 재개 경로는 추가하지 않았습니다.

첫 집중 실행은 줄 길이 정적 오류로 중단됐습니다. 보강한 복수 근거 fixture는 evidence ID 중복, 이어서 보존된 미래 재시도 시각 때문에 실패해 각각 고유 ID와 실행 가능한 시각으로 수정했습니다. 해당 사례의 단독 재검증을 통과했습니다. 리뷰 보완으로 실행 중 replay의 실제 백업/복원 범위를 복구한 뒤 전체 검증을 다시 실행했으며, 이때 줄 길이 오류로 정적 단계가 한 번 중단돼 수정했습니다. 최종 전체 검증은 보완한 백업/복원을 포함해 통과했습니다. 테스트 프로젝트·볼륨은 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았으며 운영 배포·원격 CI는 별도 범위입니다.


### 생성 작업 점유와 lease 제어 검증

2026-12-06 기존 생성 job에 ID별 점유·lease 갱신/반납·만료 회수 내부 함수를 연결했습니다. 기존 control→세션→job 잠금과 날짜/고정 계획·실행 소유권 검사를 재사용하며, source/published version 불일치도 슬롯/문항 저장과 함께 차단합니다. 60초 lease는 당일 deadline을 넘기지 않습니다. 작업/세션 생성 상태는 같은 루트 트랜잭션에서 바꾸고 원본·검증된 초안·ID·재시도 시각·복구 정보를 보존합니다. 오류와 commit 실패는 호출자가 전체 rollback해야 합니다. 상세 계약은 [생성 작업 점유 설계](design/quiz-and-learning.md#314-생성-작업-점유와-lease-회수의-구현-계약)를 따릅니다.

새 migration·운영 설정·명령·외부 호출은 없습니다. 이 함수는 실제 큐 스캔/자동 실행기·현재 근거/시도/비용 검사·생성/공개 서비스·Today GET/POST·복원 재개를 제공하지 않습니다. job 잠금을 먼저 보유한 dispatcher에서 호출하지 않으며 큐 실행기 연결은 기존 잠금 순서를 검토한 후 진행합니다. 날짜가 바뀐 작업은 실행을 거부하고 자동 EXPIRED 마감은 후속 생성 서비스에서 처리합니다. 예산/복구 보류와 최종 작업을 점유 함수로 재개하지 않습니다.


기존 문항 저장을 포함한 첫 집중 검증은 단위 627개·통합 103개를 통과했습니다. 최종 상태/복원 사례를 보강한 집중 검증은 단위 627개·새 통합 49개를 통과했습니다. 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 358.588초이며 단위 627개·PostgreSQL 통합 838개가 실패·오류·skip 없이 통과했습니다. 기준 revision `cad106c` 위의 미커밋 실행 코드로 검증했으며 이후에는 기록 문서만 갱신했습니다. 통합 pytest는 258.90초, 통합 명령 단계는 264.460초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다.

실제 control 잠금 대기에서 두 점유자의 commit/rollback 수렴과 만료 회수 후 대기하던 이전 소유자의 갱신 거부를 확인했습니다. 새 token만 기존 문항 저장에 사용할 수 있고 이전 token의 갱신·반납·늦은 결과는 거부합니다. validated 문항/전체 Claim·슬롯과 고정 입력·ID·재시도 시각 보존, 유효 lease/이른 재시도·예산/복구 보류·최종 작업의 무변경, 자정 lease 상한·날짜 변경·source/published 불일치 차단과 손상 계획/상태 거부도 확인했습니다. job/세션 UPDATE·commit·DML 후 날짜/lease 만료에 오류를 주입하고 주입 지점 도달까지 확인해 두 상태와 원본이 전체 rollback되는 것을 검증했습니다.

복원 준비·새 FULL 뒤에도 전역 복구 보류로 새 점유를 거부하고 입력/초안을 보존합니다. 실제 백업/복원 검증은 기존 RUNNING 생성 작업과 주관식 작업·완료/실행 중 replay와 게시 값을 함께 보존하며 복원 준비 후 미완료 작업을 차단하는 범위를 유지합니다. 초기 Ruff 검사에서 줄 길이·import를 정리한 뒤 정식 집중·전체 검증은 모두 통과했습니다. 테스트 프로젝트·볼륨은 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았으며 운영 배포·원격 CI는 별도 범위입니다.


### 생성 요청과 호출 시도 저장 검증

2026-12-06 생성 작업에 논리 request ID·전체 입력 snapshot/hash·슬롯별 품질 회차·개별 통신 시도 이력의 내부 저장/조회 함수를 추가했습니다. 같은 ID 재전송·실행 소유권·날짜·학습/복원 보류를 검사하고, 시작한 시도는 결과가 없어도 사용한 번호로 보존합니다. 부분 성공은 실패 슬롯만 다음 품질 요청으로 이어가며 3회 통신/품질 한도를 새 ID나 회수로 초기화하지 않습니다. Retry-After 원본과 최소 재시도 시각도 고정하며 확정 결과·원본/회차 변경·시도 삭제는 DB trigger로 거부합니다. 상세 계약은 [설계](design/quiz-and-learning.md#315-생성-요청과-호출-시도-영속화의-구현-계약)를 따릅니다.

`0015_generation_requests`는 빈 요청·요청 슬롯/회차·시도 테이블만 추가합니다. 기존 job·슬롯·점수·학습 상태를 seed/재계산하지 않습니다. 기존 DB에 새 코드를 배포할 때는 운영 절차대로 백업 후 명시적 migration이 필요하며 앱 기동에 자동 적용하지 않습니다. 이번 작업은 운영 앱/DB에 migration을 적용하지 않습니다.

실제 백업 fixture는 현재 생성 계획에 가짜 두 번째 슬롯을 명시적으로 추가하고, 첫 요청의 RESPONDED 결과와 두 번째 요청의 STARTED를 내부 저장 함수로 기록합니다. 같은 백업에 두 요청의 입력·회차와 확정/미완료 시도·원래 token/epoch·번호를 포함합니다. 복원 준비는 생성 job만 차단하고 요청/회차/시도 원본은 그대로 보존하며, 새 FULL 뒤에도 이 이력을 재작성하거나 자동 재개하지 않는지 검사합니다. 기존 완료/실행 중 replay·게시 결과와 응답/채점 보존 범위도 유지합니다.

실제 외부 호출·현재 지식/시도/비용 허가·job 재시도 예약과 jitter·추가 품질 검사·문항 공개/API·복구 재개는 후속 범위입니다. 이 함수는 현재 명시적 SCRIPTED 계획의 기록 기반이며 STARTED 등록이나 `created=true` 반환만으로 호출 허가를 뜻하지 않습니다. 새 공개/기동 경로와 운영 명령을 추가하지 않았습니다.

집중 검증은 전체 단위 627개·새 통합 49개를 통과했습니다. 동일 요청/시도의 재전송과 원본/hash 보존·상충 결과 거부·통신/품질 한도·부분 성공·Retry-After·결과 없는 시도의 회수 후 번호 유지·이전 소유자의 늦은 결과 거부를 확인했습니다. 실제 control 잠금 경쟁에서 선행 commit/rollback에 수렴하는지, 저장 단계·commit·날짜/lease 만료 오류에서 전체 상태가 rollback되는지도 검사했습니다. migration은 기존 이력 보존·빈 신규 테이블·metadata 일치와 downgrade/re-upgrade·실패 시 DDL rollback을 확인합니다. 원본/확정 이력의 DB 변경·삭제 거부와 복원 보류도 포함합니다.

초기 정적 검사에서 import/줄 길이를 정리했습니다. 첫 전체 실행은 기존 migration 검증 다섯 곳의 기대 테이블 목록에 신규 테이블이 빠져 실패했습니다. 기존 데이터의 완전 일치 검사는 유지하고 현재 metadata의 추가 테이블이 모두 비어 있어야 한다는 검사로 보완했으며, 재실행 전 형식 오류도 수정했습니다. 다음 전체 실행은 단위/통합을 모두 통과했지만 실제 복원 후 같은 manifest ID를 다시 가져오는 fixture의 내용 불일치로 실패했습니다. 두 번째 슬롯용 UNDERSTAND 목표를 seed에만 추가한 것이 원인이었으며, 후속 export fixture도 같은 선언을 유지하도록 수정했습니다. 같은 revision의 원래/수정 fixture가 각각 seed와 불일치/일치하는 것을 격리 컨테이너에서 확인했습니다. 이를 기존 문제로 분류하거나 검증을 생략하지 않았습니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 357.334초이며 단위 627개·PostgreSQL 통합 887개가 실패·오류·skip 없이 통과했습니다. 기준 revision `fd88951` 위의 미커밋 실행 코드로 검증했으며 이후에는 설명·검증 기록 문서만 갱신했습니다. 통합 pytest는 255.26초, 통합 명령 단계는 261.151초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 수정한 export로 같은 manifest의 NOOP와 새 FULL의 반영·철회 Claim의 출제 불가, 복원 후 요청/시도와 기존 이력 보존을 확인했습니다. 테스트 프로젝트·볼륨은 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/LLM·Windows 수동 검증은 변경하거나 실행하지 않았으며 운영 배포·원격 CI는 별도 범위입니다.

### 대역 생성 내부 서비스 검증

2026-12-06 `generate_scripted_drafts`에서 기존 점유·요청/시도 저장·공통 출력 검증·초안 저장을 연결했습니다. 현재 모든 고정 근거의 출제 게이트를 재검사하고, STARTED commit/연결 반환 후 대역을 한 번 호출하며 결과와 초안/전체 근거를 한 트랜잭션에 저장합니다. 현재 근거·날짜·token/lease/epoch와 복원/학습 보류는 준비 및 결과 쓰기 경계에서도 확인합니다. 자세한 동작과 잠금 순서는 [대역 생성 계약](design/quiz-and-learning.md#316-대역-생성-호출과-비공개-초안-저장의-구현-계약)을 따릅니다.

서비스는 개발/테스트의 기존 `ScriptedLearningLlmClient`와 명시적인 bool 허가만 받습니다. 운영·미설정·다른 구현체·명시적 예산 차단은 DB 준비/호출 전에 거부합니다. 대역 timeout은 30초이며 남은 lease가 commit 여유 15초를 포함한 45초보다 짧으면 갱신합니다. 자정 때문에 확보할 수 없으면 호출 없이 준비 전체를 rollback합니다. 실제 모델 timeout·월 비용 예약은 구현하지 않았습니다.

새 migration·환경 설정·운영 명령은 없습니다. 운영 DB와 기존 설정에 적용할 변경도 없으며 새 API·기동 동작을 열지 않았습니다. 자동 실행/재시도 예약·추가 문항 품질 검사·최종 마감/공개·Today API·복원 재개는 후속 범위입니다. 현재는 job RUNNING과 비공개 초안을 유지하며 원격 CI·운영 앱/DB·실제 Vault/유료 LLM·Windows 수동 검증과 구분합니다.

리뷰 보완 전 집중 검증은 단위 627개·새 통합 42개를 통과했습니다. 실제 client 진입 시 별도 연결에서 STARTED가 이미 보이고 풀의 연결이 반환된 것을 확인했습니다. MCQ/주관식의 정답/rubric·전체 근거 저장과 같은 ID의 재전송 무변경, batch 부분 성공 보존·실패 슬롯만 다음 회차 등록, 정상 오류/timeout·취소와 재시도 수 보존을 검사했습니다. 운영·다른 client·미설정·bool 아닌 허가·명시적 차단은 준비/호출하지 않습니다.

출력에서 인용하지 않은 두 번째 Claim도 비활성 scope·SYNCING·검증 철회·내용 변경·학습 목표 철회·삭제·근거 만료에 따라 호출 전 또는 결과 쓰기를 막는지 확인했습니다. 같은 내용의 정상 재검증은 허용하면서 원래 request와 문항의 revision을 보존합니다. 호출 중 복원·실행 교체·학습 보류·날짜 변경 뒤에는 초안을 저장하지 않습니다. 근거 gate 거부를 DML 뒤에 주입해 준비 전체 또는 결과/초안 전체 rollback을 확인했고, prepare/result commit과 근거 INSERT 오류의 주입 지점 도달·부분 저장 없음도 검사했습니다. 짧은 lease 갱신·자정의 timeout 여유 부족·실제 import 잠금 대기와 정상 수렴을 포함합니다.

초기 정적 검사에서 새 테스트의 미사용 import와 줄 길이를 정리했습니다. 첫 집중 실행의 새 통합 36개가 통과한 뒤 쓰기 후 근거 재검사·부분 성공·lease·실제 잠금 사례를 보강했습니다. 재실행은 import 순서 오류로 정적 단계에서 한 번 중단돼 수정했으며, 최종 집중 42개가 모두 통과했습니다. 실패를 숨기거나 skip/xfail로 우회하지 않았습니다.

리뷰 보완 전 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 375.383초이며 단위 627개·PostgreSQL 통합 929개가 실패·오류·skip 없이 통과했습니다. 기준 revision `90956a9` 위의 미커밋 실행 코드로 검증했으며 이후에는 설명·검증 기록 문서만 갱신했습니다. 통합 pytest는 271.71초, 통합 명령 단계는 276.983초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 새 스키마가 없으므로 기존 요청/시도와 완료/실행 중 replay·응답의 실제 백업/복원 범위를 유지했습니다. 테스트 프로젝트·볼륨을 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows 수동 검증은 실행하거나 변경하지 않았습니다.

리뷰에서 초기 시간 여유 확인 뒤의 DML·근거 검사로 시간이 소모되면 남은 lease가 timeout보다 짧아도 호출 준비가 성공하는 경로를 확인했습니다. 읽기 전용 메모리 시계 주입으로 남은 lease 20초에서 준비가 성공하는 것을 재현한 뒤, 신규 시도는 최종 검사 후 commit 직전에도 45초 여유가 있어야 하도록 보완했습니다. 슬롯 UPDATE·최종 근거 검사·마지막 실행 경계 검사 중 각각 40초가 지난 것으로 주입하는 세 회귀 사례에서 호출 없음·준비 전체 무변경 rollback을 확인했습니다. 실제 대기를 늘리거나 실패를 숨기지 않았습니다.

생성 서비스와 replay 게시의 Vault/scope 잠금은 기존 자격 모듈의 `lock_knowledge_state`로 공통화했습니다. 실제 잠금 종류·순서·범위와 caller의 트랜잭션 수명은 유지하며 출제/과거 효과의 판정 규칙은 합치지 않았습니다. 보완 후 집중 검증은 단위 627개와 생성 서비스 45개·기존 replay 게시 36개를 합친 통합 81개를 통과했습니다.

리뷰 보완 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 382.899초이며 단위 627개·PostgreSQL 통합 932개가 실패·오류·skip 없이 통과했습니다. 기준 revision `90956a9` 위의 미커밋 실행 코드로 검증했고 이후에는 설명·검증 기록 문서만 갱신했습니다. 통합 pytest는 278.32초, 통합 명령 단계는 284.007초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결과 실제 백업/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 모두 포함하며 테스트 프로젝트·볼륨을 정리했습니다. 비공개 결과·빌드 캐시는 남겼고 운영 앱/DB·실제 Vault/유료 LLM·Windows는 변경하지 않았습니다.

### 생성 재시도 판정과 영속 예약 검증

2026-12-06 기존 계획·materialized 슬롯·요청/시도 원장으로 다음 생성을 판정하고 기존 job에 다음 실행 시각을 저장하는 내부 함수를 추가했습니다. 통신 재시도는 같은 요청 ID/입력을, 정상 품질 실패는 실패 슬롯만 새 요청을 사용합니다. jitter를 포함한 실제 예약 시각은 next_run_at에 저장하고, 생성 서비스는 이 시각 이전의 신규 STARTED 등록을 거부합니다. 선택 우선순위·오류/복구·잠금 경계는 [구현 계약](design/quiz-and-learning.md#317-생성-재시도-판정과-영속-예약의-구현-계약)을 따릅니다.

새 migration·설정·운영 명령은 없습니다. 예약 함수는 루트 트랜잭션을 요구하며 외부 호출이나 대기·자동 반복을 실행하지 않습니다. 현재 실행의 미완료 호출은 IN_PROGRESS로 보류하며, 소진/영구 오류 슬롯만 EXCLUDED로 분류합니다. COMPLETE는 최종 성공/부분/0문항 마감·공개를 뜻하지 않고 DEADLINE도 EXPIRED를 자동 저장하지 않습니다. 자동 실행기·최종 마감/공개·Today API·복원 재개·실제 월 비용 예약은 후속 범위입니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows는 변경하지 않습니다.

첫 집중 검증은 단위 627개와 새 통합 33개·기존 생성 서비스 45개를 합친 통합 78개를 통과했습니다. 예약 중 남은 호출 여유·실제 근거 차단·슬롯 제외 rollback과 여러 슬롯의 분할/이어가기·초안 누락 보류를 보강한 최종 집중 검증은 단위 627개·통합 89개(새 44개·기존 45개)를 통과했습니다. 새 테스트의 import/형식은 집중 실행 전에 정리했으며 정식 집중 두 실행 모두 실패·오류·skip이 없습니다.

새 Session에서 저장 요청/시각 재사용과 jitter 재추첨 없음, due 직전 점유 거부와 due 후 대역 호출, Retry-After·jitter 양 끝값, 각 3회 소진과 새 ID 우회 차단, 부분 성공 원본과 전체 근거 보존을 확인했습니다. 현재 STARTED 보류·만료 회수의 미확정 시도 유지, 4개+1개의 분할 호출, 자정 여유 부족·날짜/lease/epoch·학습 보류도 검사했습니다. 실제 DB 잠금 대기의 선행 commit/rollback·원본 상태 변경 관찰과 요청 등록/시각/job/세션 변경·commit·시간/근거 경계·슬롯 제외의 오류 주입에서 전체 rollback을 확인했습니다. 복원 준비·새 FULL 후에도 요청/회차/시도·저장 시각과 복구 보류를 유지합니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 394.164초이며 단위 627개·PostgreSQL 통합 976개가 실패·오류·skip 없이 통과했습니다. 기준 revision `c832e7e` 위의 미커밋 실행 코드로 검증했으며 이후에는 설명·검증 기록 문서만 갱신했습니다. 통합 pytest는 287.73초, 통합 명령 단계는 293.455초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 새 스키마가 없어 기존 원장·next_run_at 등의 실제 백업/복원 범위를 유지했고, RETRY_WAIT 예약의 복원 준비/새 FULL 보류는 새 통합 테스트에서 별도로 확인했습니다. 테스트 프로젝트·볼륨을 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows 수동 검증과 원격 CI는 실행하지 않았습니다.

### 생성 결과 마감과 명시적 기한 종료 검증

2026-12-06 원장과 기존 초안으로 전체/부분/0문항을 마감하는 `finalize_generation`과 전날 미완료 작업을 정리하는 `expire_generation`을 추가했습니다. 공개 표식·세션/작업·남은 슬롯 제외는 한 트랜잭션이며 원본·요청/시도·예약 시각은 보존합니다. 현재 전체 Claim·초안/근거 일치·질문/보기 fingerprint·동일 세션 중복·마지막 공개 후 30일 경계를 검사합니다. 조건과 안전한 보류·잠금·후속 범위는 [마감·기한 종료 계약](design/quiz-and-learning.md#318-생성-결과-마감과-명시적-기한-종료의-구현-계약)을 따릅니다.

새 migration·운영 설정·운영 명령은 없습니다. 두 함수는 내부 서비스이며 앱 기동·GET·폴링·실제 브라우저에 연결하지 않았습니다. 중복 초안의 자동 품질 재생성, 영구 지식 변경의 무효화/EMPTY, import의 학습 효과/replay 연결과 실제 LLM/비용 예약·복원 재개도 후속 범위입니다. 사용자는 아직 운영 화면에서 이 생성 기능을 실행할 수 없습니다.

초기 집중 실행은 단위/통합 테스트 모듈의 같은 파일명 때문에 수집 오류로 중단됐으며 단위 파일명을 분리했습니다. 두 번째 집중 실행은 오류 주입 fixture가 여러 Claim에 같은 ID의 snapshot을 써 DB 제약에서 거부된 1건과, 기존 재시도 테스트의 고정 시각/실제 DB 감사 시각 혼용 4건으로 실패했습니다. fixture를 한 Claim으로 제한하고 미시작 요청의 예정 시각을 감사용 created_at 대신 저장된 job.next_run_at에서 읽도록 보완했습니다. 생성 감사 시각을 예약보다 1시간 뒤로 주입해도 새 Session에서 동일 시각을 재사용하는 회귀 테스트를 추가했습니다.

보완 후 집중 검증은 단위 634개·통합 95개를 실패·오류·skip 없이 통과했습니다. 전체/부분/0문항과 조기 마감 거부, deadline을 넘는 Retry-After·현재 STARTED 보류·30일 직전/정확 경계·비공개/무효화 공개 이력·현재 전체 근거·원본 불일치·동시 마감의 선행 commit/rollback·단계별 오류·복원/만료 보존을 확인했습니다. 이후 모든 슬롯의 서로 다른 문항을 함께 공개하는 사례 1개를 추가했으며 최종 전체 검증 대상에 포함합니다.

첫 전체 검증은 정적 검사와 단위 634개를 통과한 뒤 통합 실행이 종료 코드 143으로 중단됐습니다. 통합 JUnit 결과가 없어 전체 통과로 기록하지 않으며 종료 신호의 발생 주체는 확인하지 못했습니다. 실행한 격리 프로젝트·볼륨은 정리됐습니다.

리뷰 보완 전 실행 코드를 재검증한 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 393.750초이며 단위 634개·PostgreSQL 통합 1,028개가 실패·오류·skip 없이 통과했습니다. 기준 revision `e535df2` 위의 미커밋 실행 코드이며 이후에는 설명·검증 기록만 갱신했습니다. 통합 pytest는 287.79초, 통합 명령 단계는 293.199초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 포함합니다. 새 스키마가 없어 기존 백업/복원 대상을 유지했으며, 완료 생성의 복원 준비 보존과 미완료 생성의 원자적 마감/만료는 새 통합 51개에서 확인했습니다. 기존 재시도에 감사 시각 분리 회귀 1개와 fingerprint 단위 7개도 추가했습니다. 테스트 프로젝트·볼륨은 정리했고 비공개 결과·빌드 캐시는 남겼습니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows와 원격 CI는 변경하거나 검증하지 않았습니다.

리뷰 보완으로 공개 슬롯의 최신 품질 요청·마지막 RESPONDED 성공 내용과 초안을 대조합니다. 낮은 단계의 내부 API로 VALIDATED 초안과 STARTED/실패/미시작/원장 누락을 함께 만든 경우에도 변경 없이 거부하며, 다른 성공 내용을 기록한 원장도 거부합니다. 회수 전 STARTED 이력을 남긴 정상 재시도 완료는 허용합니다. 관련 회귀 8개를 추가했고 집중 검증은 단위 634개·통합 104개(새 마감 59개·기존 재시도 45개)를 통과했습니다.

마감 rollback 검증은 성공 슬롯 1개와 영구 오류의 GENERATING 슬롯 1개를 준비합니다. 슬롯 쓰기 직전 오류를 제외한 나머지 실패 지점에서 EXCLUDED UPDATE가 실제 1행에 적용됐는지 확인하고, job/세션/commit·근거/날짜/lease 실패 뒤 두 슬롯·원장·공개 표식 모두 원래 상태로 복구되는지 검사합니다.

리뷰 보완 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 409.043초이며 단위 634개·PostgreSQL 통합 1,036개가 실패·오류·skip 없이 통과했습니다. 기준 revision `e535df2` 위의 미커밋 실행 코드이며 이후에는 설명·검증 기록만 갱신했습니다. 통합 pytest는 302.47초, 통합 명령 단계는 308.129초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 모두 포함합니다. 마감 통합 59개·fingerprint 단위 7개·기존 재시도 시각 회귀 1개를 포함하며 테스트 프로젝트·볼륨을 정리했습니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows와 원격 CI는 변경하거나 검증하지 않았습니다.

### 생성 품질 실패와 재시도·마감 연결 검증

2026-12-06 새 정상 응답을 RESPONDED 원장·초안으로 저장하기 전에 같은 job의 성공 초안과 최근 30일 공개 이력을 비교하도록 연결했습니다. 중복 슬롯은 INVALID_ITEM으로 기록하고 기존 예약·최종 마감 함수를 재사용합니다. 성공 초안과 확정 원장은 보존하며, 실패 슬롯만 다음 품질 회차로 이어집니다. 두 슬롯 중 하나가 반복 중복되면 PARTIAL, 모두 소진되면 FAILED로 마감합니다. 통신 오류의 같은 요청 재시도와 품질 오류의 새 요청을 구분하며 기존 각 3회 한도를 유지합니다. 상세 기준은 [품질 실패 연결 계약](design/quiz-and-learning.md#319-생성-결과-저장-전-품질-검사와-재시도마감-연결의-구현-계약)을 따릅니다.

집중 검증은 다음 명령으로 단위 634개·통합 177개를 실패·오류·skip 없이 통과했습니다. 새 품질 통합 28개와 기존 생성 서비스 45개·재시도 45개·마감 59개를 포함합니다. 반환 순서와 무관한 슬롯 우선순위·기존 성공 보존·실패 슬롯만 재시도·전체/부분/0문항·30일 직전/정확 경계·MCQ/주관식·비공개/무효화/PARTIAL 이력·완료 시도 재전송·동시 결과의 실제 잠금 대기·단계별 쓰기/commit 및 근거/날짜/lease 오류의 전체 rollback을 확인했습니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_quiz_generation_quality.py \
  tests/integration/test_quiz_generation_service.py \
  tests/integration/test_quiz_generation_retry.py \
  tests/integration/test_quiz_generation_finalization.py
```

집중 검증 뒤 기존 실패 분류와 제공된 토큰 사용량을 함께 보존하는 회귀 1개를 추가했습니다. 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 429.210초이며 단위 634개·PostgreSQL 통합 1,065개가 실패·오류·skip 없이 통과했습니다. 새 품질 통합 29개를 포함합니다. 기준 revision `b8c8925` 위의 미커밋 실행 코드이며 이후에는 설명·검증 기록만 갱신했습니다. 통합 pytest는 319.51초, 통합 명령 단계는 324.968초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 모두 포함합니다. 새 스키마가 없어 기존 백업/복원 대상을 유지했으며 실행한 격리 프로젝트·볼륨을 정리했습니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows와 원격 CI는 변경하거나 검증하지 않았습니다.

새 migration·운영 설정·명령·HTTP 경로는 없습니다. 자동 실행기와 실제 LLM/비용 예약·Today/제출 API·import 무효화는 후속 범위이며, 이 검증은 실제 모델의 의미적 정확성이나 브라우저 공개를 확인한 것이 아닙니다.

리뷰 보완으로 과거 이력 fixture의 원본 슬롯을 현재 job과 계획의 slot_no로 선택하고, 문항도 해당 slot_id로 연결했습니다. 슬롯·문항 조회 순서를 뒤집은 상태에서 초안 유무 두 경우 모두 과거 계획·슬롯·문항이 일치하는 회귀 2개를 추가했습니다.

리뷰 보완 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 427.904초이며 단위 634개·PostgreSQL 통합 1,067개가 실패·오류·skip 없이 통과했습니다. 기준 revision `b8c8925` 위의 미커밋 실행 코드이며 이후에는 설명·검증 기록만 갱신했습니다. 통합 pytest는 317.90초, 통합 명령 단계는 323.390초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 모두 포함합니다. 새 품질 통합 29개와 fixture 정합성 회귀 2개를 포함하며 실행한 격리 프로젝트·볼륨을 정리했습니다. 운영 앱/DB·실제 Vault/유료 LLM·Windows와 원격 CI는 변경하거나 검증하지 않았습니다.

### 생성·replay 영속 실행기 검증

2026-12-06 기존 생성·replay 작업을 FastAPI lifespan에서 자동 처리하도록 연결했습니다. 단일 Uvicorn 프로세스의 실행기 하나가 매 주기에 DB/schema 준비를 검사하고 replay → 생성/만료 순서로 처리합니다. 기본 주기는 1초, 일반 오류 뒤에는 5초이며 다음 실행 시각은 기존 DB 원장을 따릅니다. 새 일일 세션·작업을 만들지 않고 복원/예산 보류를 자동 해제하지 않습니다. 자세한 점유·오류·종료 계약은 [실행기 설계](design/quiz-and-learning.md#320-생성replay-영속-실행기와-앱-수명주기의-구현-계약)를 따릅니다.

기존 설치·migration·Compose 기동 명령을 그대로 사용합니다. 새 서비스·migration·운영 의존성·비밀 환경변수는 없습니다. 운영 앱은 현재 무료 replay와 전날 미공개 생성의 만료만 처리하며, 실제 LLM/비용 연결 전의 당일 생성은 보존합니다. 개발/테스트에서 앱 factory에 대역과 `scripted_generation_allowed=True`를 함께 명시한 경우에만 기존 생성 호출 서비스를 실행합니다. 새 HTTP 출제 경로나 실제 사용 가능한 퀴즈 화면을 제공하는 단계는 아닙니다.

`learning_worker_started`·`learning_worker_stopped`·`learning_worker_deferred` 이벤트로 실행 수명과 오류를 확인할 수 있습니다. 오류 로그는 기존 JSON formatter를 사용해 안전한 code·예외 종류·프레임만 남기고 응답/노트/비밀값·예외 메시지는 기록하지 않습니다. Compose app의 종료 유예는 45초이며 정상 종료는 현재 작업을 마친 뒤 연결 풀을 정리합니다. 유예를 넘겨 강제 종료되면 다음 시작에서 lease가 만료된 같은 작업을 회수합니다. 현재 생성/통신 시도·성공 문항·replay 원본을 지우거나 초기화하지 않습니다. 운영 환경의 WSL/Windows 재시작은 이번 변경으로 다시 실행하지 않았습니다.

중간 DB 상태를 고정하는 기존 HTTP 테스트는 factory의 `start_worker=False`를 명시하고, 실행기 수명주기·DB 통합 테스트는 실행기를 켜서 검증합니다. 최초 집중 실행은 단위 639개를 통과했으나 새 통합 테스트 4개가 실패했습니다. 복원 함수의 Engine 입력을 Session으로 잘못 사용한 두 곳·기존 fixture 작업 수 가정 한 곳과, 차단 이슈가 새 FULL만으로 해제된다는 잘못된 테스트 전제를 수정했습니다. 마지막 사례는 같은 내용의 명시적 새 검증 revision으로 검증 철회를 회복하는 시나리오로 바꿨으며 기존 차단 정책을 변경하지 않았습니다.

보완 후 다음 집중 명령은 단위 639개·통합 108개(실행기 27개·기존 생성 서비스 45개·replay 게시 36개)를 실패·오류·skip 없이 통과했습니다. due/재시작/회수·통신/품질 한도·성공 보존·현재 근거·복원 보류·동시 실행·실제 잠금 건너뛰기·점유 rollback·계산 중 lease 갱신·기본 앱 수명주기의 실제 replay 처리를 확인했습니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_learning_worker_generation.py \
  tests/integration/test_learning_worker_replay.py \
  tests/integration/test_quiz_generation_service.py \
  tests/integration/test_learning_replay_publication.py
```

집중 검증 뒤 기존 Database.readiness_code를 매 주기에 재사용해 DB 연결 또는 migration head가 준비되지 않았을 때 작업을 시작하지 않는 경계를 추가하고 단위 회귀 2개를 보완했습니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 444.709초이며 단위 641개·PostgreSQL 통합 1,094개가 실패·오류·skip 없이 통과했습니다. 실행기 단위 7개·통합 27개를 포함합니다. 기준 revision `d36512a` 위의 미커밋 실행 코드이며 이후에는 설명·검증 기록만 갱신했습니다. 통합 pytest는 336.36초, 통합 명령 단계는 342.192초입니다. 정적/형식·호스트 Python 3.10 호환·프론트엔드 타입/린트/빌드·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·잘린 복원 rollback을 모두 포함합니다. 실행한 격리 프로젝트·볼륨을 정리했으며 새 스키마가 없어 기존 백업 대상을 유지했습니다. 실제 Vault·유료 LLM·운영 앱/DB·Windows와 원격 CI는 변경하거나 검증하지 않았습니다.

### import 의존 문항 무효화 검증

2026-12-06 [Issue #82](https://github.com/maeng0830/personal-learning-app/issues/82)에서 지식 FULL 반영과 문항·학습 효력 변경을 연결했습니다. 새 migration·환경변수·명령·유료 호출·퀴즈 HTTP 경로는 없습니다. 기존 등록 export만 읽고 새 head와 최초 무효화·응답 EXCLUDED·source version 증가·replay 등록을 한 import 트랜잭션으로 저장합니다. 원본 문항/전체 근거와 답변·확정 점수/feedback은 보존하며 아직 결과가 없는 응답만 NULL 점수로 무효 마감합니다. 실제 계산은 기존 영속 실행기가 수행합니다.

scope 비활성화·동기화 일시 차단·단순 근거 만료는 새 사용만 보류합니다. 새 답변 저장 진입점은 지식 → control 순서로 잠근 뒤 현재 게이트를 검사합니다. 읽기 전용 문항 게이트는 REPEATABLE READ snapshot에서 사용하며 자정 판정 조회도 caller의 미저장 변경을 자동 flush하지 않습니다. 전날 공개 세션의 미제출은 문항 무효화 전에 확정하고 최초 무효화 시각을 소급하거나 ABANDONED를 뒤집지 않습니다. 세부 동작과 후속 API의 보호 의무는 [구현 계약](design/quiz-and-learning.md#321-import-의존-문항-무효화와-현재-사용-게이트의-구현-계약)을 따릅니다.

import POST·이력 GET의 `follow_up_status=LEARNING_REPLAY_PENDING`은 현재 전역 학습 계산 대기이며 import 실패나 해당 이력만의 고정 상태가 아닙니다. 계산 대기가 없으면 `NOT_REQUIRED`입니다. GET은 작업을 생성하지 않습니다. 복원 보류 중 새 FULL이 문항을 무효화해도 replay는 BLOCKED_BY_RECOVERY로 남으며 전역 보류와 기존 생성 승인 조건을 해제하지 않습니다.

초기 집중 실행에서 READY 전환을 lease 해제보다 먼저 flush해 기존 CHECK를 위반한 문제를 수정했습니다. READY와 lease 해제를 함께 flush하고 원래 만료 시각을 보관해 마지막에 재검사합니다. 추가 테스트의 잘못된 목표값·등록 인자·lease/작업 상태 fixture도 바로잡았습니다. 기존 import 이후 검증은 새 영구 무효화의 기대값으로 갱신했으며, 학습 선언 불일치처럼 판단을 보류하는 경우와 일시 차단의 검증은 유지했습니다. 이전 스키마를 만드는 migration 테스트 세 곳은 준비용 지식 fixture에만 아직 없는 문항 연동을 끄고, 최신 schema에서 기존 인증·지식 보존을 계속 검사합니다. 동시성 검증은 새 지식 잠금이 control보다 먼저 대기하는 실제 PostgreSQL 상태를 확인합니다.

보완 후 아래 두 집중 실행은 각각 단위 641개와 통합 74개·51개를 통과했습니다. 첫 실행은 문항 무효화·현재 게이트·API 최종 인증·자정 경계·다중 세션 부분 rollback·기존 replay 게시/잠금, 두 번째는 migration·실행기·생성 공개 보호와 replay 등록/복원 직렬화를 포함합니다. 전체 검증 중 추가로 발견한 기존 fixture/기대값을 수정하기 위해 이전 전체 실행은 중단했으며 전체 성공으로 기록하지 않습니다. 최종 전체 결과는 아래에 별도로 기록합니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_quiz_invalidation.py \
  tests/integration/test_learning_replay_publication.py \
  tests/integration/test_quiz_response_storage.py::test_different_items_receive_commit_ordered_unique_receipts \
  tests/integration/test_quiz_grading_storage.py::TestSubjectiveGradingStorage::test_restore_waiting_for_registration_blocks_the_same_job

bash scripts/check-tests.sh \
  tests/integration/test_import_tokens.py::test_migration_preserves_existing_knowledge_and_auth \
  tests/integration/test_learning_worker_replay.py \
  tests/integration/test_quiz_generation_finalization.py::test_current_claims_hold_publication_and_import_invalidates_permanent_facts \
  tests/integration/test_learning_replay_storage.py
```

집중 검증 후 자정 조회의 자동 flush 방지 회귀를 추가했습니다. 이후 전체 검증에서 단위 641개·통합 1,132개와 HTTP/DB 재연결은 통과했으나 백업 이후 원본 DB를 진전시키는 검증에서 실패했습니다. 검증 철회가 미완료 응답을 제외해 source version을 2에서 3으로 올리고 채점을 취소하는데도 검증 스크립트가 이전 값을 요구한 것이 원인이었습니다. 백업 시점에는 기존 RUNNING/원본/version을, 철회 반영 후에는 CANCELLED·NULL 점수의 INVALIDATED 결과·새 EXCLUDED와 version 증가를 각각 검사하도록 보완했습니다. 복원 후 재동기화도 같은 기준을 적용하되 기존 확정 결과·이벤트·projection과 복원 보류는 계속 보존하는지 확인합니다.

격리 프로젝트에서 백업·복원 단계만 먼저 재실행해 실제 custom dump·격리 복원·TTY 복원 준비/비밀번호 재설정·새 FULL의 무효화/제외와 잘린 복원의 전체 rollback을 통과했습니다. 이 실행은 전체 테스트 통과로 집계하지 않습니다. 수정한 스크립트는 프로젝트의 Python 3.10 대상 Ruff/형식 검사도 통과했습니다.

리뷰 반영 전 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 516.332초이며 단위 641개·PostgreSQL 통합 1,132개가 실패·오류·skip 없이 통과했습니다. 새 무효화 통합 37개와 기존 실행기의 학습 선언 보류/검증 철회 제외 분리 사례를 포함합니다. 리뷰 전 실행 코드의 결과이며 기준 revision은 `d997b13`입니다. 이후 리뷰 보완과 검증은 아래에 별도로 기록합니다. 통합 pytest는 397.94초, 통합 명령 단계는 404.050초입니다. 잠금 의존성/이미지 빌드·프론트엔드 타입/린트/빌드·Python 정적/형식과 호스트 3.10 호환·HTTP/DB 재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·재동기화 무효화/제외·잘린 복원 rollback을 모두 확인했습니다. 결과는 `.local/test-results/pla-test-runtime-5ac7a75e2d3947018d0acbda37628356/summary.json`에 있으며 실행한 격리 프로젝트·볼륨은 정리했습니다.

리뷰 보완에서는 이전/신규 Claim 데이터를 먼저 비교해 변경·제거된 기존 의존성으로 대상 문항을 좁혔습니다. 변경이 없으면 학습 이력 조회와 control 잠금을 생략하며, 같은 import의 Vault 잠금 안에서는 동일 Claim/hash/학습 단위의 영구효력 판정을 재사용합니다. 캐시는 import마다 새로 만들고 제출/조회에는 적용하지 않습니다. 새 SQL 계측 사례 두 개는 동일 내용·제목 변경의 새 FULL에서 학습 이력을 읽거나 잠그지 않는지 확인하고, 다중 세션 rollback 사례는 현재 Claim 판정 조회가 문항 수만큼 반복되지 않는지 검사합니다. 제출/import 경쟁 검증도 기존 wait_for_control 헬퍼로 실제 PostgreSQL Vault 잠금 대기를 확인한 뒤 해제하도록 보완했습니다. 기존 답변/주관식 저장 설계와 아키텍처 현황도 현재 잠금·게이트 동작과 일치시켰습니다.

첫 집중 실행의 주석 줄 길이 오류를 수정한 뒤, 다음 명령은 단위 641개·통합 120개를 실패·오류·skip 없이 통과했습니다. 이 집중 실행을 전체 성공으로 집계하지 않습니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_quiz_invalidation.py \
  tests/integration/test_knowledge_storage.py \
  tests/integration/test_learning_replay_publication.py
```

리뷰 반영 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 444.730초입니다. 단위 641개·PostgreSQL 통합 1,134개(무효화 통합 39개 포함)가 실패·오류·skip 없이 통과했습니다. 정적/형식·프론트엔드 타입/린트/빌드·호스트 Python 3.10 호환·HTTP/DB 재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 복원 준비/비밀번호 재설정·재동기화·잘린 복원 rollback까지 성공했고 테스트 프로젝트·볼륨을 정리했습니다. 통합 pytest는 334.19초, 통합 명령 단계는 340.014초입니다. 기준 revision `d997b13` 위의 최종 실행 코드로 검증했으며 이후에는 문서 설명·결과만 갱신했습니다. 결과 파일은 `.local/test-results/pla-test-runtime-9f2388f3ac974a02b086b18ae4369760/summary.json`입니다.

실제 Vault·유료 LLM·운영 앱/DB·WSL/Windows 재시작과 원격 CI는 이번 작업에서 실행하지 않았습니다. 이 검증 시점에는 공개 Today·문항/제출/결과 API와 화면, 미생성 고정 슬롯의 EMPTY 마감·명시적 복원 재개가 후속 단계였습니다. 이후 Today/문항 조회와 EMPTY 마감 연결은 아래 기록을 따릅니다.

### 후보 선정과 Today·공개 문항 API 검증

2026-12-06 [Issue #84](https://github.com/maeng0830/personal-learning-app/issues/84)에서 후보/Recipe 선정과 관리자 세션 전용 `GET /api/v1/quiz/today`, 빈 JSON의 `POST /api/v1/quiz/today/generate`, `GET /api/v1/quiz/sessions/{id}`를 연결했습니다. GET은 세션/job/학습 identity·날짜 종료·호출/비용을 만들지 않고 일관된 읽기 snapshot으로 상태만 반환합니다. POST는 같은 날짜 세션/job을 재사용하며 현재 날짜·근거·projection·실행 허가와 최종 인증을 검사합니다. 세부 선정 규칙·조회 DTO·재개·종료는 [구현 계약](design/quiz-and-learning.md#322-후보recipe-선정과-today공개-문항-api의-구현-계약)을 따릅니다.

운영 설정에서는 실제 provider·비용 예약이 연결되기 전까지 NOT_CONFIGURED입니다. 개발/테스트에서 `create_app`에 명시적으로 주입한 대역과 실행 허가만 검증에 사용하며 운영 환경변수·자동 seed·새 migration을 추가하지 않았습니다. 실제 오늘 화면의 자동 POST와 제출/결과 API·주관식 채점 실행은 아직 제공하지 않습니다. 새 경로에서 기존 정답/해설·rubric·Claim 원문·내부 입력을 반환하지 않고 미공개/무효/일시 차단 질문도 숨깁니다.

고정 근거 중 일부가 영구 무효화되면 기존 작업의 남은 생성을 중단하고 이미 완성된 안전 문항만 PARTIAL로 공개합니다. 없으면 EMPTY/NO_VALID_ITEMS로 당일 종료합니다. 기존 계획·요청·품질/통신 횟수는 보존하고 새 배치·추가 호출·당일 대체 출제를 만들지 않습니다. 일시 scope 차단·단순 근거 만료 또는 승인 없는 복원 작업은 이 방식으로 자동 종료하지 않습니다.

초기 집중 검증에서 기존 미구현 경로의 404 기대값을 새 API의 DB 미준비 503으로 갱신했습니다. 복구 상태의 CHECK를 충족하지 않은 테스트 데이터와, 미완성 슬롯을 공개 이력처럼 취급한 노출 fixture를 바로잡았습니다. 코드/테스트 형식 검사 실패도 수정한 뒤 재실행했으며 실패한 실행을 성공으로 집계하지 않습니다. 보완 후 관련 통합 189개와 단위 641개를 통과했고, 주요 연결 상태의 아래 집중 검증은 단위 641개·신규 통합 52개가 실패·오류·skip 없이 통과했습니다. API 등록→기존 실행기 처리→3 MCQ/1 SUBJECTIVE 공개, 동시/반복 POST·job 없음 복구, 24시간 경계/모든 핵심 Claim/Recipe 보정, 권한/CSRF·최종 날짜/근거/인증 rollback, 질문의 명시적 공개 필드·자정 무변경 조회, 부분/EMPTY 종료·늦은 실행 거부·원장 보존과 복원 승인 경계를 확인했습니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_quiz_today_api.py \
  tests/integration/test_quiz_selection.py \
  tests/integration/test_quiz_question_api.py \
  tests/integration/test_quiz_generation_knowledge_close.py
```

집중 실행 결과는 `.local/test-results/pla-test-focused-55ca80c1195c4b34a6070bdb2f96ff35/summary.json`입니다. 전체 기반 검증과 구분합니다. 실제 Vault·유료 LLM·운영 앱/DB·Windows/WSL 재시작·원격 CI는 이번 작업에서 실행하지 않았습니다. 문항 생성/풀이 UI·제출/결과·주관식 채점 실행과 로컬 복원 승인 CLI는 후속 단계입니다.


첫 전체 실행은 단위 641개와 통합 1,185개를 통과했으나 실행기 수명주기 테스트 1개의 이전 404 기대값에서 실패했습니다. 새 Today API의 미인증 401/AUTH_REQUIRED를 확인하도록 보완했습니다. 추가로 선정 계획의 크기/모델 검증 실패를 새 행 없이 준비 불가로 처리하는 경계를 검사했습니다. 두 대상의 집중 재검증은 단위 641개·통합 2개를 통과했습니다(`.local/test-results/pla-test-focused-a0c62b605bb0401cabfeefbab1056018/summary.json`). 이전 전체 실행을 전체 성공으로 집계하지 않으며 이후 전체 결과는 별도로 기록합니다.


최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 487.634초입니다. 단위 641개·PostgreSQL 통합 1,187개(신규 API/선정/공개 보호/근거 철회 종료 통합 53개 포함)가 실패·오류·skip 없이 통과했습니다. 프론트엔드 타입/린트/빌드·Python Ruff/형식·호스트 Python 3.10 호환·HTTP 기동·읽기 전용 export·DB 중단/재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·재동기화·잘린 복원의 전체 rollback도 확인했습니다. 통합 pytest는 371.38초, 통합 명령 단계는 377.260초이며 DB 재연결은 49.735초, 백업/복원은 39.945초입니다. `b8e0b70` 위의 최종 실행 코드로 검증한 뒤 문서 설명·검증 기록만 갱신했습니다. 결과는 `.local/test-results/pla-test-runtime-ff22ab0670fa4aea96e1d27d349848d5/summary.json`이며 실행한 격리 프로젝트·볼륨은 정리했습니다. 실제 Vault·유료 LLM·운영 앱/DB·Windows/WSL 재시작과 원격 CI는 이 결과에 포함하지 않습니다.


#### Today API 리뷰 보완 검증

2026-12-07 리뷰에서 부분 공개의 비공개 초안과 복원 작업 마감의 경계를 보완했습니다. 자정 미제출 조회는 실제 공개된 VALIDATED 슬롯만 필수 문항으로 취급하며, EXCLUDED로 보존한 비공개 초안은 무효화 시각이 없어도 제외합니다. 다른 문항의 영구 철회와 학습 목표의 일시 사용 불가가 겹쳐 부분 공개된 뒤 공개 문항을 모두 제출한 경우, 다음 날 조회·종료 저장이 잘못 ABANDONED로 바뀌지 않는지 확인했습니다.

원장의 COMPLETE는 초안 완성과 시도 소진을 함께 나타내므로 추가 호출 없는 보류 작업을 일괄 소진으로 거부하지 않습니다. GET은 RESUME만 안내하고 POST에서 기존 job을 READY/PARTIAL/FAILED로 마감합니다. 현재 epoch의 승인·전역 보류 해제·게시 projection·현재 근거·당일 날짜와 최종 인증은 유지하며 client/비용 허가나 45초 호출 여유 없이도 기존 결과를 마감할 수 있습니다. 새 실행 점유·요청·시도·예약은 없고 snapshot·카운터·next_run_at은 보존합니다. 정상 실행 마감과 같은 저장 함수를 재사용하고, 실제 추가 호출이 남은 작업은 기존 호출 허가/재시도 조건을 계속 적용합니다.

첫 집중 검증은 단위 641개·관련 통합 113개를 통과했습니다(`.local/test-results/pla-test-focused-0815b4c6c20643e2b8c255919d8521b2/summary.json`). 최종 경계 사례를 추가한 뒤 아래 검증은 단위 641개·보류 마감 통합 10개를 통과했습니다. 전체/부분/실패 × 복원/예산 차단의 같은 ID 마감, 승인 거부, 최종 인증·근거·날짜 실패의 전체 rollback과 원장/시각 보존을 확인했습니다. 두 집중 실행은 일부 사례가 겹치며 고유 테스트 수로 합산하지 않습니다.

```bash
bash scripts/check-tests.sh tests/integration/test_quiz_blocked_completion.py
```

두 번째 결과는 `.local/test-results/pla-test-focused-c0cb92c9c6d0460a8203a20d358b2ca0/summary.json`입니다. 전체 기반 검증 결과는 아래에 별도로 기록합니다.


리뷰 보완 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 449.035초입니다. 단위 641개·PostgreSQL 통합 1,198개(이번 기능 신규 64개, 그중 리뷰 회귀 11개)가 실패·오류·skip 없이 통과했습니다. 통합 pytest는 340.42초, 통합 명령 단계는 345.963초입니다. 정적/형식·프론트엔드 타입/린트/빌드·호스트 Python 3.10 호환·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 custom dump/격리 복원·TTY 복원 준비/비밀번호 재설정·재동기화·잘린 복원의 전체 rollback을 확인했고 테스트 프로젝트·볼륨을 정리했습니다. 최종 실행 코드를 검증한 뒤에는 문서 설명·검증 기록만 갱신했습니다. 결과 파일은 `.local/test-results/pla-test-runtime-ce99d6192e4141e7ad8a5d1a00f5bfbe/summary.json`이며 기준 revision `b8e0b70` 위의 미커밋 변경 상태입니다. 실제 Vault·유료 LLM·운영 앱/DB·Windows/WSL 재시작·원격 CI는 이 검증에 포함하지 않습니다.

### 답변 제출과 주관식 채점 실행 검증

4-E-2는 관리자 쿠키 전용 `POST /api/v1/quiz/items/{item_id}/answers`, `GET /api/v1/quiz/items/{item_id}/result`, `GET /api/v1/quiz/sessions/{session_id}/result`와 기존 영속 실행기의 주관식 채점을 연결합니다. 제출 POST는 원본/확신도·접수 순번과 객관식 결과 또는 주관식 고정 계획/job을 먼저 저장합니다. 같은 키/입력은 200으로 재수락하고 최초는 201입니다. GET은 채점·학습 반영 상태를 조회할 뿐 새 작업·호출을 만들지 않습니다. 상세 필드와 공개 제한은 [구현 계약](design/quiz-and-learning.md#323-답변-api와-주관식-채점-실행의-구현-계약)을 따릅니다.

답변 JSON만 최대 24 KiB이며 나머지 API는 기존 4 KiB 제한을 유지합니다. 예시 payload는 아래와 같습니다. 문항 ID/version과 선택지는 실제 공개된 값을 사용하고 같은 제출의 네트워크 재전송에서는 키/입력을 그대로 유지합니다.

```json
{
  "submission_key": "00000000-0000-0000-0000-000000000001",
  "question_version": 1,
  "answer": {"format": "SUBJECTIVE", "text": "사용자의 답변"},
  "confidence": 3
}
```

`0016_grading_attempts`는 빈 시도 원장과 불변 trigger만 추가합니다. 기존 운영 DB는 백업 후 이 문서의 업데이트 절차로 migration해야 하며 앱 기동이 자동 적용하지 않습니다. 이 작업에서는 운영 migration을 실행하지 않았습니다. 실제 백업 검증 fixture에는 미완료 STARTED 시도도 넣어 컨테이너 재생성·전체 dump/격리 복원·복원 준비·후속 import 뒤 요청 ID/hash·원래 token/epoch·시도 수와 답변 원본 보존을 확인합니다.

채점 실행은 개발/테스트의 명시적 대역/실행 허가만 사용합니다. 60초 lease, 30초 호출 timeout, 15초 commit 여유이며 호출 전 STARTED commit/연결 반환과 결과·job·학습 이벤트/replay·진행 상태의 원자적 저장을 적용합니다. 형식/점수 오류는 즉시 FAILED·NULL, 통신 오류만 최초 포함 최대 3회입니다. 2초/4초+0~1초 jitter와 Retry-After 중 늦은 시각을 DB에 보존합니다. 유실된 STARTED는 소비한 시도이며 3회 소진 뒤 네 번째 호출을 하지 않습니다. 일반 예외/commit 실패는 원본을 보존하고 최소 5초 뒤 같은 작업을 재검사합니다. 최종 미채점·복원 보류를 자동 부활시키지 않습니다.

집중 검증 명령:

```bash
bash scripts/check-tests.sh \
  tests/integration/test_quiz_answer_api.py \
  tests/integration/test_quiz_grading_execution.py \
  tests/integration/test_grading_attempts_storage.py
```

집중 검증은 단위 641개·새 통합 58개를 종료 코드 0으로 통과했습니다. 결과 파일은 `.local/test-results/pla-test-focused-9c1844752bed4e6783ee84c1bc338f87/summary.json`입니다. 원본/시도 우선 commit·호출 중 연결 반환, 동시 제출/worker, 요청/횟수/backoff의 재시작 보존, 형식/점수 실패와 NULL 분모, lease 회수/최종 만료/commit 실패 rollback, 무효화/복원 중 늦은 결과, 일시 차단/다음 날짜의 수락 답변 처리, 읽기 무변경·정답 비노출·인증/CSRF·본문 상한, migration/제약/불변 trigger를 확인했습니다.

개발 중 정적 검사의 import/줄 길이/미사용 변수와 테스트의 시각 혼용·대역 호출 기록 자료형·잘못된 DB engine의 commit 주입·비공개 fixture 상태 제약을 보완했습니다. 최초 실패를 전체 성공으로 처리하지 않고 수정 후 집중 검증을 다시 실행했습니다. 마지막으로 fixture 시각을 worker/replay/실행 경계 전체에 맞추고 최종 전체 기반 검증에 포함했습니다.

퀴즈/결과/이력 UI, 복원 dry-run·명시적 재개 CLI, 실제 제공자·비용 예약/정산은 후속 범위입니다. 실제 Vault·유료 LLM·운영 앱/DB·Windows/WSL 재시작·원격 CI는 이번 작업에서 실행하지 않았습니다.

최종 전체 검증 `bash scripts/check-runtime.sh`는 종료 코드 0으로 완료했습니다. 단위 641개·통합 1,256개(새 통합 58개), 실패·오류·skip 0개이며 프론트엔드 타입/린트/빌드·Python 정적/형식·HTTP·DB 재연결·실제 백업/격리 복원·복원 실패 rollback을 통과했습니다. STARTED 시도와 원본은 컨테이너 재생성/복원 준비/후속 import 뒤에도 보존됐습니다. 결과는 `.local/test-results/pla-test-runtime-7f3145fc49f84068ad8d069388852d36/summary.json`이며 총 507.792초, 통합 단계 396.662초(pytest 389.64초), DB 재연결 49.165초·백업/복원 40.121초입니다. 이번 테스트 프로젝트/볼륨은 정리됐습니다. 검증 후에는 문서 설명·검증 기록만 수정했습니다.

### Today·풀이·결과 UI 검증

4-F-1은 기존 Today·공개 문항·제출·결과 API를 React 화면에 연결합니다. `/today`, `/quiz/{session_id}`, `/quiz/{session_id}/result`로 직접 접속하거나 새로고침할 수 있습니다. `/`·`/login`은 로그인 후 Today로 표시하고 이력·학습 현황은 다음 4-F-2에 남깁니다. 브라우저에서 실제 문제를 만들고 푸는 흐름은 명시적인 대역을 주입한 격리 개발/테스트에서 검증하며 운영은 실제 제공자/비용 연결 전까지 NOT_CONFIGURED를 유지합니다. 새 환경변수·migration·운영 의존성은 없습니다. 기존 실행 이미지에 화면을 반영하려면 이 문서의 이미지 업데이트 절차를 따릅니다.

실제 Today 진입은 준비 GET 뒤 필요한 생성 POST를 한 번 수행합니다. 같은 진입의 promise를 공유하고 최초 요청 완료 전에는 재진입 버튼을 잠시 비활성화합니다. 이후 3초 폴링·포커스·보임 상태 변경·상태 재확인·DB 연결 복구는 GET만 수행합니다. 날짜/준비 조건이 바뀌어 START/RESUME가 보여도 실제 Today 재진입 전에는 추가 POST를 보내지 않습니다. 이는 생성 예약을 브라우저 로딩 effect마다 새로 만드는 동작을 방지합니다.

답변/확신도는 최초 제출에서 키와 함께 메모리에 고정합니다. 통신 오류 후에는 저장 여부를 읽고 같은 키/입력으로만 재전송합니다. 다른 탭에서 먼저 수락했으면 서버 답변을 표시합니다. 조회/인증 연결 장애 중에는 같은 화면의 초안을 유지하되 사용을 중지하고, 인증 해제 시 개인 화면·메모리 답안을 제거합니다. 로그인·로그아웃·만료 뒤 오래된 인증 응답으로 개인 화면이 다시 열리지 않도록 기존 인증 조회도 취소합니다. 브라우저 영속 저장소에는 답안·키·인증을 쓰지 않습니다.

결과는 저장·채점·학습 반영 대기와 최종 미채점을 구분하고 적용 조건·해설을 제출 뒤에만 표시합니다. 어느 조회에서든 영구 무효화를 확인하면 늦은 이전 결과의 점수/정답을 다시 노출하지 않습니다. 목록과 결과 집계가 다르면 총점을 표시하지 않고 최신 결과를 기다립니다. 부분·0문항·생성 실패·전날 종료·일시 차단·복원 보류도 구분합니다. 자세한 동작과 후속 범위는 [화면 구현 계약](design/quiz-and-learning.md#324-today풀이결과-화면의-구현-계약)을 따릅니다.

브라우저 집중 검증은 다음 명령을 사용합니다. 실제 Chromium과 격리 PostgreSQL·앱/영속 실행기를 사용하며, 대역의 검증된 응답 외에 실제 Vault나 LLM API를 사용하지 않습니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_browser_quiz.py \
  tests/integration/test_browser_auth.py
```

프론트엔드 진입 제어 테스트는 `frontend/`의 `npm test`이며 Node 기본 테스트 도구를 사용합니다. 고정 Node 이미지의 프론트엔드 빌드 단계에서 테스트→린트→타입/빌드를 함께 수행합니다. 신규 패키지는 추가하지 않았고 잠금 파일도 바꾸지 않았습니다. Node 테스트는 StrictMode의 cleanup/remount 순서, 떠난 화면의 지연 GET, 응답 유실 후 재진입, 숨겨진 진입과 인증/응답 오류가 추가 생성 POST를 만들지 않는지 검증합니다. Chromium은 실제 운영용 React 빌드를 사용합니다.

초기 집중 검증에서 effect 의존성과 TypeScript의 중첩 속성 narrowing, 테스트의 긴 문자열을 수정했습니다. 브라우저 테스트의 입력 legend/결과 판정 혼동과 최초 진입 중 시각 변경, 정상적으로 적게 선정된 READY를 품질 실패 PARTIAL로 오인한 fixture도 보완했습니다. 실제 PARTIAL은 일부 슬롯이 품질 시도를 소진하도록 재현합니다. 복원 메시지 중복을 제거하고, 오래된 문항/요약 응답을 고정해도 정답·총점이 재노출되지 않는 경계를 추가했습니다. 이미 통과한 검증과 실패/미완료 실행을 구분하며 최종 상태는 전체 검증 결과로 확인합니다.

전체 실행 전 집중 검증에서 기존 인증 포함 브라우저 15개를 통과했고, 보완한 부분/0문항·복원·오래된 결과·지연 인증 경계 5개와 생성 실패 종료 1개도 각각 종료 코드 0으로 통과했습니다. Python 단위 648개와 Node 진입 제어 7개도 통과했습니다. 집중 결과 파일은 `.local/test-results/pla-test-focused-e3fe698ca96c4785afdb56dd617d6248/summary.json`, `.local/test-results/pla-test-focused-f8725a48259f4868ad59b00691995dd1/summary.json`, `.local/test-results/pla-test-focused-3ab4b0f692aa482c9662096ad75eba79/summary.json`입니다. 이들은 전체 통합 검증을 대신하지 않습니다.

실제 Vault·유료 LLM·운영 앱/DB 배포·Windows/WSL 재시작·원격 CI는 이번 작업에서 실행하지 않았습니다. 모바일 폭과 키보드/라벨/상태 안내를 확인하지만 전체 접근성 인증을 주장하지 않습니다. 자동 브라우저 검증에서 trace·스크린샷·영상·쿠키 저장 파일은 생성하지 않습니다. 이력·게시된 학습 현황 API/화면과 복원 명시적 재개 CLI는 후속 작업입니다.

첫 전체 검증은 단위 648개·통합 1,273개(신규 브라우저 17개), Node 진입 제어 7개와 HTTP/DB 재연결·실제 백업/격리 복원·실패 rollback을 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-runtime-345183b55f124ad6b9db4e6f1f4f409f/summary.json`, 592.244초). 이후 최초 GET이 끝나기 전의 숨김→표시와 인증 중단→복구 경계를 추가 점검하여 최초 가시성을 고정하고 이탈한 진입의 취소를 유지하도록 보완했습니다. Node 회귀 2개를 더했으므로 이 첫 전체 결과를 최종 코드의 결과로 대신하지 않고 전체 검증을 다시 수행했습니다.

리뷰 전 실행 코드의 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 596.468초입니다. Node 진입 제어 9개·Python 단위 648개·PostgreSQL 통합 1,273개가 실패·오류·skip 없이 통과했습니다. 통합에는 신규 퀴즈 브라우저 17개와 기존 인증 브라우저 4개를 포함합니다. 프론트엔드 린트/타입/빌드·Python 정적/형식·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·잘린 복원 실패의 rollback을 확인했고 테스트 프로젝트·볼륨을 정리했습니다. 결과는 `.local/test-results/pla-test-runtime-6f5201d015044b11b7ac7e40ec7b13d7/summary.json`이며 기준 revision `219d797` 위의 미커밋 변경 상태입니다. 통합 단계는 487.772초(pytest 480.95초), DB 재연결은 47.107초, 백업/복원은 36.914초입니다. 이 실행 이후에는 문서 설명·검증 기록만 갱신했습니다.

리뷰 보완에서는 개별 결과의 영구 무효화를 세션 화면에도 전달하여 목록/요약이 갱신되기 전까지 총점을 숨깁니다. 해당 화면에서 확인한 무효화를 기억하므로 늦은 이전 결과로 되돌리지 않습니다. 화면 종료 뒤 도착한 제출 성공/오류는 UI 상태를 변경하지 않으며 인증 세션이 교체되면 이전 화면·초안을 제거합니다. 서버가 수락한 답변·채점 작업은 그대로 보존합니다. 집중 검증은 단위 648개·새 Chromium 회귀 3개를 종료 코드 0으로 통과했습니다. 개별 무효화 선행/목록·요약 갱신 후 집계 복구와 로그아웃 후 재로그인/다른 탭의 세션 교체 뒤 늦은 401을 확인했습니다. 첫 실행의 테스트 줄 길이 오류를 정리한 뒤 다시 검증했으며 결과는 `.local/test-results/pla-test-focused-c76ec669d2f64d9d89b0dc52ae668ba4/summary.json`입니다.

리뷰 보완 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 616.248초입니다. Python 단위 648개·PostgreSQL 통합 1,276개가 실패·오류·skip 없이 통과했습니다. 통합에는 퀴즈 브라우저 20개(리뷰 회귀 3개 포함)와 기존 인증 브라우저 4개를 포함합니다. 고정 Node 빌드의 진입 제어 9개·린트/타입/빌드도 집중 검증에서 통과했으며 동일 입력의 최종 전체 실행에서는 이미지 캐시를 재사용했습니다. Python 정적/형식·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·잘린 복원 실패 rollback을 확인하고 테스트 프로젝트·볼륨을 정리했습니다. 결과는 `.local/test-results/pla-test-runtime-eb03c481bc2b4c1793c994114806b9d1/summary.json`이며 기준 revision `219d797` 위의 미커밋 변경 상태입니다. 통합 단계 506.713초(pytest 499.95초), DB 재연결 51.649초, 백업/복원 36.346초입니다. 이 실행 이후에는 문서 설명·검증 기록만 갱신했습니다. 실제 Vault·유료 LLM·운영 배포·원격 CI는 실행하지 않았습니다.

### 이력·게시된 학습 현황 검증

4-F-2는 `/history`·`/learning` 화면과 관리자 쿠키 전용 `GET /api/v1/quiz/history`, `GET /api/v1/learning/summary`를 연결합니다. 상단 학습 메뉴와 브라우저 뒤/앞 이동·새 탭·새로고침을 지원하며 이력 페이지의 cursor를 URL에 유지합니다. 이력 조회는 기존 진행/자정 판정을 재사용하고, 현황은 게시된 계산과 현재 지식의 출제 조건을 구분합니다. 두 API는 읽기 전용이고 조회·폴링·재연결에서 세션/학습 identity/job·유료 호출을 만들지 않습니다. 정확한 필드·페이지·게시/보류 계약은 [구현 계약](design/quiz-and-learning.md#325-이력게시된-학습-현황의-구현-계약)을 따릅니다.

NEW/due는 현재 핵심 Claim 게이트를 통과한 단위이고, 숙련도 순서·고확신 오답은 기존 게시 계산입니다. 현재 지식에서 빠지거나 일시 차단된 학습 기록은 보존해 별도로 안내합니다. 계산 중에는 이전 게시 값, 복원 중에는 신뢰 확인 대기를 표시합니다. 상태 행이 게시 version과 다르면 수치를 숨깁니다. 목록은 각 최대 10개이며 counts는 전체입니다. version/유효 응답 수는 십진 문자열로 전달합니다. 새 migration·환경변수·운영 의존성은 없습니다. 운영 반영에는 기존 이미지 업데이트 절차를 따릅니다.

집중 검증 명령은 다음과 같습니다.

```bash
bash scripts/check-tests.sh \
  tests/integration/test_learning_overview_api.py \
  tests/integration/test_browser_learning_overview.py \
  tests/integration/test_browser_quiz.py \
  tests/integration/test_quiz_selection.py
```

첫 API/기존 선정 집중 검증은 단위 650개·통합 35개를 통과했습니다(`.local/test-results/pla-test-focused-7595f3a299014f9e9d2f0727a9218f8c/summary.json`). 추가한 실제 Chromium·동시 게시 snapshot·BIGINT 경계를 포함한 집중 검증은 단위 650개·통합 61개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-8c212274230045448d7db346e20d4ea5/summary.json`). 이후 미리보기 상한/전체 수 분리와 새 이력 삽입 후 cursor 유지 2개도 별도로 통과했습니다(`.local/test-results/pla-test-focused-6fecf778feb04d9e8373e22e6489814c/summary.json`). 초기 정적 검사의 import/줄 길이를 정리했고 실패를 성공으로 기록하지 않았습니다. 집중 검증은 전체 기반 검증을 대신하지 않습니다.

자동 검증에는 실제 Vault·유료 LLM·운영 앱/DB 배포·Windows/WSL 재시작·원격 CI를 포함하지 않습니다. 브라우저는 격리 DB·명시적 대역·운영용 React 빌드를 사용하고 trace·스크린샷·영상·쿠키 저장 파일을 생성하지 않습니다. 모바일/키보드 확인은 전체 접근성 인증을 의미하지 않습니다. 복원 명시적 재개 CLI와 여러 날짜/장애를 포함한 전체 루프 검증은 다음 단계입니다.

첫 전체 실행은 기존 퀴즈 브라우저의 연속 제출 후 학습 반영 대기에서 실패했습니다. 입력이 바뀐 replay를 안전하게 거부한 뒤 재시도를 예약했지만, 브라우저 fixture의 `_now`가 고정돼 예약 시각에 도달하지 못했습니다. 실패 상세를 먼저 확인하기 위해 해당 실행의 테스트 컨테이너만 중단했으며 전체 결과는 종료 코드 2·통합 1개 실패/56개 통과로 기록됐습니다(`.local/test-results/pla-test-runtime-b2c464f3b8054ee8b70cde0cc939a737/summary.json`). 이 실행의 HTTP/DB 복구·백업/복원은 미실행입니다. 날짜는 명시적으로 고정하고 경과 시간은 monotonic clock으로 진행하도록 fixture를 보완했습니다. replay 게시를 한 번 보류시킨 뒤 재시도·현황 게시가 수렴하는 실제 Chromium 회귀를 추가했으며 운영의 재시도·계산 정책은 바꾸지 않았습니다.

시계 보완 후 집중 검증은 단위 650개·브라우저 7개를 종료 코드 0으로 통과했습니다. 새 현황 5개와 기존 전체 풀이/재접속·날짜 변경 2개이며, 보류 후 재시도에서도 중복 응답/채점/학습 이벤트 없이 게시 version이 수렴함을 확인했습니다. 결과 파일은 `.local/test-results/pla-test-focused-0618786661734e419329c026f8c584bf/summary.json`입니다. 최종 전체 실행은 아래 결과로 구분하여 나머지 회귀와 운영 복구 경로를 확인했습니다.

후속 전체 실행은 단위 650개 통과 뒤 통합 단계에서 종료 신호 143으로 중단됐습니다. 테스트 실패 메시지와 완성된 통합 결과 파일이 없어 성공/실패 수를 추정하지 않았습니다(`.local/test-results/pla-test-runtime-8842d99e08a84e418a433ab13700d81c/summary.json`). 해당 테스트 프로젝트·볼륨은 정리됐고 HTTP/DB 복구·백업/복원은 미실행입니다. 실행 세션을 유지하는 PTY로 전체 검증을 다시 수행했습니다.

최종 실행 코드의 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 607.491초입니다. Python 단위 650개·PostgreSQL 통합 1,312개가 실패·오류·skip 없이 통과했습니다. 신규 통합은 조회 API 31개·Chromium 5개이며 기존 퀴즈·인증 브라우저도 포함했습니다. 고정 Node 이미지의 진입 제어 9개·린트/타입/빌드는 집중 검증에서 통과했고 동일 입력의 최종 전체 실행에서는 이미지 캐시를 재사용했습니다. Python 정적/형식·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·잘린 복원 실패의 rollback을 통과했으며 테스트 프로젝트·볼륨을 정리했습니다. 결과 파일은 `.local/test-results/pla-test-runtime-340f76db0fa74025ae48539c77fd2503/summary.json`이며 기준 revision `95e55da` 위의 미커밋 변경입니다. 통합 단계는 500.721초(pytest 494.70초), DB 재연결 49.114초, 백업/복원 37.013초입니다. 이 실행 이후에는 문서 설명·검증 기록만 수정했습니다. 실제 Vault·유료 LLM·운영 배포·원격 CI는 실행하지 않았습니다.

### 복원 계획 조회와 명시적 재개 CLI 검증

2026-12-10, [Issue #92](https://github.com/maeng0830/personal-learning-app/issues/92) 범위에서 기존 recovery CLI의 dry-run/TTY 재개와 실제 격리 복원 도구의 후속 명령 안내를 연결했습니다. 신규 migration은 replay에 확인한 head와 이전 작업의 종료 사유를 기록합니다. 작업을 수락했던 snapshot·시도·원래 Retry-After를 보존하며, 생성 승인과 실제 Today POST를 분리합니다. 입력 재현 불가 시에도 보류된 재계산 필요를 기록합니다.

개발 중 첫 집중 검증은 새 단위 테스트의 TTY 모의 설정과 pytest 출력 캡처의 교체 순서 때문에 실패했습니다. 모의 설정을 테스트 본문에서 적용하도록 고쳤고 CLI 단위 19개를 직접 통과했습니다. 이어진 DB 검증에서는 불변 시도 번호를 UPDATE하던 새 테스트 두 개가 제약 위반으로 실패했습니다. 기존 시도는 유지하고 후속 시도를 추가하는 이력으로 보완했습니다. 정적 검사에서 발견한 테스트 import·문자열 길이·호스트 스크립트 Python 3.10 형식 문제도 고쳤습니다. 이 실패 실행을 전체 검증 성공으로 취급하지 않습니다.

`bash scripts/check-tests.sh tests/integration/test_recovery_resume.py tests/integration/test_grading_attempts_storage.py tests/integration/test_learning_projection_storage.py tests/integration/test_learning_replay_storage.py`는 종료 코드 0, 단위 657개·통합 114개를 통과했습니다(`.local/test-results/pla-test-focused-811ce3a5e86c4937bf49c0238456b5f7/summary.json`). 동시 적용·오래된 실행 결과·빈 복원의 재검증·최종 replay 실패의 부활 방지를 추가한 집중 실행은 단위 657개·복원 재개 통합 29개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-8372050d52b741ddbdc97b744dc19f4a/summary.json`). 이후 재현 불가 입력의 보류된 replay 필요 기록과 회귀 1개를 더했으므로 이 집중 결과를 최종 코드 전체 성공으로 대신하지 않습니다.

자동 검증은 가상 Vault와 명시적 ScriptedLearningLlmClient를 사용합니다. 실제 provider·비용 예약/정산·운영 앱/DB 배포·실제 Vault·Windows/WSL 재기동·원격 CI는 실행하지 않습니다. 실제 유료 호출의 복원은 5단계 이후 검증해야 합니다.

첫 전체 실행은 단위 657개 통과 후, 기존 `test_quiz_generation_requests.py`의 이전 revision fixture에서 새 replay 필드를 조회해 실패했습니다. 통합 1,342개 중 1,341개가 통과했고 마이그레이션 이력 보존 1개가 실패했습니다(`.local/test-results/pla-test-runtime-2e847b20a76f4feba6608cdc339e2218/summary.json`, 종료 코드 1, 544.870초). HTTP/DB 복구·실제 백업/격리 복원은 미실행이며 테스트 프로젝트·볼륨은 정리됐습니다. 현재 스키마에서 fixture를 만든 뒤 이전 revision으로 downgrade해 과거 스키마의 데이터를 준비하고, 재업그레이드가 원래 데이터와 새 NULL 필드를 보존하는지 검증하도록 보완했습니다. 같은 방식을 적용한 세 마이그레이션 회귀는 과거 스키마 검사나 metadata 대조를 생략하지 않습니다. 해당 생성 요청 이력 회귀의 집중 재검증은 단위 657개·통합 1개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-55857f48639d481da711566fbc8a363c/summary.json`).

보완 전 두 번째 전체 실행은 종료 코드 0, 총 632.080초로 단위 657개·통합 1,342개와 HTTP/DB 재연결·실제 백업/격리 복원·TTY 재개·잘린 복원 rollback을 통과했습니다(`.local/test-results/pla-test-runtime-6469eab2caa44b1abd343f3f19c3f372/summary.json`). 최종 점검 중 취소된 replay와 게시된 replay의 생성 시각이 같으면 UUID 정렬에서 취소 이력이 먼저 선택될 수 있음을 확인했습니다. 최신 target 선택에서 RECOVERY_SUPERSEDED 이력을 제외하도록 보완했고, 생성 시각 동률과 취소 UUID가 더 큰 조건의 집중 회귀는 단위 657개·통합 1개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-c886ec424d7643909bc502f3c7883d16/summary.json`). 실행 코드가 바뀌었으므로 이 앞선 전체 성공을 최종 결과로 대신하지 않습니다.

최종 실행 코드의 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 647.234초입니다. Python 단위 657개·PostgreSQL 통합 1,343개가 실패·오류·skip 없이 통과했습니다. 신규 CLI 단위 7개·복원 재개 통합 31개와 기존 브라우저/학습 검증을 포함했습니다. Python 정적/형식·호스트 Python 3.10 호환·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 복원 준비/비밀번호 재설정/dry-run/명시적 재개·반복 재개의 무변경·잘린 복원 실패 rollback을 확인했습니다. 프론트엔드의 고정 입력 검증/빌드는 같은 입력의 기존 Docker 캐시를 재사용했습니다. 통합 명령 단계는 531.526초(pytest 525.33초), DB 재연결은 51.182초, 백업/복원은 43.886초입니다. 테스트 프로젝트·볼륨을 정리했으며 결과는 `.local/test-results/pla-test-runtime-414cd9e2052c41df99601d3e0abdadd9/summary.json`입니다. 기준 revision `c68a509` 위 미커밋 코드로 실행했고 이 실행 이후에는 문서 설명·검증 기록만 갱신했습니다. 실제 Vault·유료 LLM/비용 정산·운영 배포·Windows/WSL 재기동·원격 CI는 실행하지 않았습니다.

리뷰 보완에서는 미채점 답변도 학습 이벤트 저장과 같은 계산 입력·단위/Recipe 연결 검증을 먼저 적용하도록 연결했습니다. 미지원 알고리즘/Recipe version과 필수 parameters·기여 가중치·문항 난도 누락은 REQUIRES_REVIEW로 보류합니다. 검증은 NULL 점수를 사용하며 원본 답변·시도·결과·학습 이벤트를 만들거나 덮어쓰지 않습니다. 공통 아키텍처와 지식 가져오기 설계의 재개 미구현 설명도 현재 제공 범위로 갱신했습니다. 집중 검증은 단위 657개·통합 123개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-e3d9e9112594495bbb49199ba1d28043/summary.json`). 기존 이벤트/채점 경로와 신규 보류 회귀 5개를 포함하며, 앞선 전체 결과를 이 리뷰 수정의 최종 전체 검증으로 대신하지 않습니다.

리뷰 반영 후 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 668.136초입니다. 단위 657개·PostgreSQL 통합 1,348개가 실패·오류·skip 없이 통과했습니다. 복원 재개 통합은 신규 입력 보류 5개를 포함한 36개이며, 기존 답변/결과·학습 이벤트·브라우저와 migration 검증도 포함합니다. Python 정적/형식·호스트 Python 3.10 호환·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 재개·반복 재개의 무변경·잘린 복원 rollback을 확인하고 테스트 프로젝트·볼륨을 정리했습니다. 프론트엔드의 고정 입력 검증/빌드는 동일 입력의 기존 캐시를 재사용했습니다. 통합 명령 단계는 554.306초(pytest 548.28초), DB 재연결은 51.173초, 백업/복원은 42.113초입니다. 결과는 `.local/test-results/pla-test-runtime-87d49dee311a4422b1fd406ef0f02ee4/summary.json`이며 기준 revision `c68a509` 위의 미커밋 변경입니다. 이후에는 문서 설명·검증 기록만 갱신했습니다. 실제 Vault·유료 LLM/비용 정산·운영 배포·Windows/WSL 재기동·원격 CI는 실행하지 않았습니다.

### 전체 학습 루프 통합 검증

2026-12-12, [Issue #94](https://github.com/maeng0830/personal-learning-app/issues/94)의 4-G-2 범위에서 개별 검증을 여러 날짜·실제 앱 종료/재기동·복원 보류/재개·이력/현황 브라우저까지 연결했습니다. 공유 준비 fixture와 서버/브라우저 수명을 분리하고, 가상 질문에는 날짜를 포함했습니다. 테스트 시계는 날짜 제어와 monotonic 경과를 함께 사용합니다. 운영 코드의 API·schema·설정·LLM 기본값은 바꾸지 않았습니다.

새 Chromium 검증 4개는 다음을 확인합니다. 첫날 고확신 오답·정답·주관식 부분 점수와 다음 날 due 우선 선정/Recipe 보정·누적 8개 응답의 게시를 연결합니다. 먼저 수락한 주관식의 TIMEOUT/Retry-After를 기록한 뒤 실제 앱을 종료하고, 다음 날 복원 준비·관리자 비밀번호 재설정·새 FULL·명시적 재개를 거쳐 새 앱/worker에서 같은 요청의 두 번째 채점 시도가 수렴하는지 확인합니다. 늦은 채점 이벤트가 마지막에 등록되어도 원래 접수 순서로 계산하며 Today GET이나 기동이 새 일일 세션을 만들지 않습니다. 자정 전후 검증 철회는 원래 점수를 보존하고 효력만 제외하며, 자정 당시 미제출 여부에 따른 종료 상태를 구분합니다.

실제 `check-database-recovery.py` 검증은 기존 custom dump/격리 restore·TTY 재개에서 끝내지 않고, 원래 예약 시각 이후의 replay 점유/계산/성공 게시까지 확인하도록 확장했습니다. 예약 시각 자체는 바꾸지 않습니다. 복원된 projection 신뢰 대기를 해제하고 원본 DB와 응답/요청/시도/이벤트 이력이 바뀌지 않는지 확인합니다. 전체 검증은 기존 실제 DB 중단/재연결·컨테이너 재생성·잘린 restore rollback도 유지합니다.

첫 집중 실행은 복원 스크립트의 긴 문자열 정적 오류로 종료 코드 1이었으며 DB 검증 성공으로 기록하지 않습니다. 보완 후 새 브라우저 집중 검증은 단위 657개·통합 4개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-74804e4da17644599b9f85578130eddc/summary.json`). 첫 전체 실행에서는 분리한 `quiz_runtime` fixture를 기존 현황 테스트 모듈에도 등록해야 했으나 누락되어 setup 오류가 발생했습니다. 해당 전체 실행은 종료 코드 130으로 중단하고 소유 테스트 프로젝트·볼륨을 정리했습니다(`.local/test-results/pla-test-runtime-b7149a6da70e4799b9374260f02e4940/summary.json`). HTTP/DB 복구와 실제 백업/복원은 미실행이며 전체 통과로 표시하지 않습니다. 누락한 fixture 등록을 보완하고 기존 현황 테스트와 새 루프를 함께 재검증합니다.

자동 검증은 격리 DB·가상 Vault·명시적 ScriptedLearningLlmClient·실제 Chromium을 사용합니다. trace·스크린샷·영상·Cookie 저장 파일을 만들지 않습니다. 실제 Vault·유료 LLM/모델 품질·미확정 비용 정산·운영 배포·Windows/WSL 재기동·원격 CI는 실행하지 않습니다. 이 구분을 유지한 상태에서 5단계의 실제 LLM 실행 계약을 검토합니다.

fixture 등록 보완 후 `bash scripts/check-tests.sh tests/integration/test_browser_learning_overview.py tests/integration/test_browser_learning_loop.py`는 단위 657개·브라우저 통합 9개를 종료 코드 0으로 통과했습니다(`.local/test-results/pla-test-focused-a6562a166bf848f7ac2eef3d32ca12d6/summary.json`). 새 루프 4개와 기존 현황/이력 회귀 5개를 함께 확인했으며 집중 결과를 전체 성공으로 대신하지 않습니다.

최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 665.671초입니다. 단위 657개·PostgreSQL 통합 1,352개가 실패·오류·skip 없이 통과했습니다. 신규 전체 루프 Chromium 4개와 기존 브라우저·지식/생성/채점/학습/replay·migration 회귀를 포함합니다. Python 정적/형식·호스트 Python 3.10 호환·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 재개·복원 projection의 성공 게시·원본 DB 보존·잘린 restore rollback을 확인했습니다. 프론트엔드의 동일 입력 검증/빌드는 기존 캐시를 재사용했습니다. 통합 단계는 591.295초(pytest 584.64초), DB 재연결은 8.196초, 백업/복원은 44.447초입니다. 테스트 프로젝트·볼륨은 정리됐으며 결과는 `.local/test-results/pla-test-runtime-54321df74678411b9fef391718d12940/summary.json`입니다. 기준 revision `836296e` 위의 미커밋 변경으로 실행했고 이후에는 문서 설명·검증 기록만 갱신했습니다. 개발/테스트 대역 기반 4단계 검증 완료이며 실제 Vault·유료 LLM/비용 정산·운영 배포·Windows/WSL 재기동·원격 CI의 완료를 뜻하지 않습니다.

리뷰 보완에서는 절대 시각 이동 시 누적 monotonic 경과를 상쇄하도록 변경했습니다. 준비에 2분이 걸린 상황을 실제 대기 없이 모사하고 무효화 원장의 시각이 자정 전후의 의도한 경계에 있는지 확인합니다. Recipe 검증은 전체 응답 수 합계 대신 식별자별 보정값·유효 응답 수를 순수 계산 결과와 비교하고, 다음 날 생성 계획에도 같은 보정값이 저장되는지 확인합니다. 첫 재검증은 Docker 권한 제한으로 빌드 전에 실패했으며, 권한을 허용한 뒤 줄 길이·포맷 검사 실패 두 건을 보완했습니다. 해당 실행들은 통합 검증 성공으로 기록하지 않습니다.

리뷰 반영 후 `bash scripts/check-tests.sh tests/integration/test_browser_quiz.py tests/integration/test_browser_learning_overview.py tests/integration/test_browser_learning_loop.py`는 종료 코드 0, 총 187.831초로 단위 657개·브라우저 통합 29개를 실패·오류·skip 없이 통과했습니다. 기존 퀴즈 20개·현황 5개·새 전체 루프 4개를 함께 확인했습니다. 결과는 `.local/test-results/pla-test-focused-1f4ca925379f4b8b8c95a78a1cf87f38/summary.json`이며 전체 검증 성공을 대신하지 않습니다.

리뷰 반영 후 첫 전체 실행은 단위 657개 통과, 통합 1,351개 통과·1개 실패로 종료 코드 1이었습니다(`.local/test-results/pla-test-runtime-0fdd1ebac054490f8ab294fba574471b/summary.json`). 자정 이후 무효화 테스트의 대기 함수가 여러 테이블을 READ COMMITTED로 순서대로 읽어, 원자적 replay 게시 전후의 이전 projection과 새 control 버전이 한 결과에 섞였습니다. 해당 테스트의 대기 snapshot만 기존 조회 helper에 REPEATABLE READ engine 옵션을 전달하도록 보완했습니다. 운영 게시 로직·시간 제한·검증 조건은 유지합니다. 실패 실행에서는 HTTP/DB 복구와 실제 백업/복원 단계에 진입하지 않았고 소유 테스트 프로젝트·볼륨을 정리했습니다.

일관된 snapshot 보완 후 `bash scripts/check-tests.sh tests/integration/test_browser_learning_loop.py`는 종료 코드 0으로 단위 657개·전체 루프 통합 4개를 통과했습니다. 자정 전후 두 케이스를 포함하며 결과는 `.local/test-results/pla-test-focused-f3b705820e624f2f999faea3accb2d8c/summary.json`입니다. 이후 최종 전체 검증을 다시 실행합니다.

그다음 전체 재실행은 정적/형식·단위 657개 통과 후 통합 실행 중 SIGTERM으로 종료 코드 143이었습니다(`.local/test-results/pla-test-runtime-7dd0f71a631744f0ad0723e50766a770/summary.json`). 통합 보고서는 생성되지 않았으며 HTTP/DB 복구·백업/복원은 미실행입니다. Docker 이벤트에서 정리 과정의 신호 전달과 테스트 컨테이너 제거는 확인했지만 최초 SIGTERM 발신 원인은 확인하지 못했습니다. 전체 성공으로 기록하지 않고 테스트 프로젝트·볼륨을 정리한 뒤 같은 최종 코드로 재실행합니다.

리뷰와 snapshot 보완을 포함한 최종 `bash scripts/check-runtime.sh`는 종료 코드 0, 총 720.576초입니다. 단위 657개·PostgreSQL 통합 1,352개가 실패·오류·skip 없이 통과했습니다. 신규 Chromium 루프 4개와 기존 회귀, Python 정적/형식·호스트 Python 3.10 호환·HTTP 기동·DB 중단/재연결·컨테이너 재생성·실제 백업/격리 복원·TTY 재개·복원 projection 게시·원본 DB 보존·잘린 restore rollback을 확인했습니다. 프론트엔드의 동일 입력 검증/빌드는 기존 캐시를 재사용했습니다. 통합 단계는 616.876초(pytest 610.32초), DB 재연결은 32.724초, 백업/복원은 47.258초입니다. 결과는 `.local/test-results/pla-test-runtime-046c8a2818ef4850821bf51bad1342d3/summary.json`이며 기준 revision `836296e` 위의 최종 미커밋 실행 코드입니다. 이후에는 이 검증 기록만 추가했습니다. 테스트 프로젝트·볼륨은 정리했습니다. 실제 Vault·유료 LLM/비용 정산·운영 배포·Windows/WSL 재기동·원격 CI는 미실행입니다.

### OpenAI 출제·채점 구현체 검증

2026-12-12, [Issue #98](https://github.com/maeng0830/personal-learning-app/issues/98)의 [5-1b 구현 경계](design/llm-execution.md#5-1b-구현-경계)를 가짜 키와 모의 HTTP로 검증했습니다. 신규 단위 테스트 48개에서 Luna·Sol의 요청과 단가, 채점 기준과 검증 발췌문 보존, 실행 설정·입력 불일치 차단, 결과 검증과 비용 미확정 구분, 전송 오류·거부·취소를 확인했습니다. 운영 앱과 worker에 연결하지 않았으며 키 등록이나 별도 운영 설정은 필요하지 않습니다. 실제 모델 접근·응답 호환성·품질·실비는 검증하지 않았습니다.

첫 전체 검증은 단위·통합과 DB 재연결 통과 뒤 백업·복원 단계에서 종료 코드 1로 끝났습니다. 공통 요청 해시 함수를 옮긴 뒤 복원 검증 스크립트의 Python 문자열에 남아 있던 이전 import와 호출을 수정했습니다. 첫 결과는 `.local/test-results/pla-test-runtime-26343c65452a4641ad4ff66630a7a3a3/summary.json`입니다.

수정 후 `bash scripts/check-runtime.sh`는 671.730초에 종료 코드 0으로 완료됐습니다. 단위 705개와 PostgreSQL 통합 1,352개가 실패·오류·건너뛰기 없이 통과했습니다. 정적·형식 검사, HTTP 기동·DB 재연결, 컨테이너 재생성, 백업·격리 복원·복원 후 학습 상태 재계산과 손상된 백업의 복원 실패 시 롤백을 확인했습니다. 최종 결과는 `.local/test-results/pla-test-runtime-eda3cbfa5bc34baea64c57c38c00abbf/summary.json`입니다.

리뷰 후 회귀 사례 16개를 추가해 OpenAI 단위 테스트는 총 64개입니다. 중간 메시지와 최종 답변 구분·명시적 거부 우선 처리, 일시적인 속도 제한과 영구적인 한도 오류 구분, 본문 수신 실패 시 HTTP 상태·요청 ID 보존, 모델 출력 문자열 오류 시 정상 사용량 보존을 확인했습니다. 공통 JSON 입력을 사용하는 기존 지식·학습 검증을 포함해 관련 단위 테스트 342개를 통과했습니다.

리뷰 반영 후 첫 전체 검증은 단위·통합·HTTP 기동 통과 뒤 DB 재시작 대기 중 종료 코드 143으로 중단됐습니다. 종료 신호의 출처는 확인하지 못했습니다(`.local/test-results/pla-test-runtime-83ab70f5f2b14d2f820cbec0c1c30042/summary.json`). 동일한 실행 코드로 `bash scripts/check-runtime.sh`를 다시 실행해 680.279초에 종료 코드 0으로 완료했습니다. 단위 721개·통합 1,352개가 실패·오류·건너뛰기 없이 통과했고 DB 재연결·백업·격리 복원·손상된 백업의 복원 실패 시 롤백과 테스트 자원 정리를 확인했습니다. 최종 결과는 `.local/test-results/pla-test-runtime-c94cec1f17544c2f94536dbb5a3b03d4/summary.json`입니다.

### 목적별 LLM 설정 검증

2026-12-12, [Issue #100](https://github.com/maeng0830/personal-learning-app/issues/100)의 관리자 인증·CSRF·Origin, 미설정·키/단가 누락·지원 종료 모델, 동시 최초 등록과 변경 충돌을 격리 PostgreSQL에서 검증했습니다. 설정 변경 전후에 고정한 요청과 기존 대역 생성 작업의 보존을 확인했습니다. Chromium으로 직접 접속과 메뉴 이동, 좁은 화면, 두 탭에서 충돌 후 해당 목적만 다시 불러오기와 다른 목적의 입력 유지, 저장 후 새로고침을 확인했습니다.

`bash scripts/check-tests.sh tests/integration/test_llm_policies.py tests/integration/test_browser_llm_settings.py`에서 단위 723개와 통합 9개가 통과했습니다. 결과는 `.local/test-results/pla-test-focused-994190fa82d94f02a74901cdc5921885/summary.json`입니다. 키는 없거나 가짜인 상태로 검증했습니다. 실제 계정·모델 접근과 API 호출, 비용 및 유료 작업의 영속 등록·재시도는 검증하지 않았습니다.

첫 전체 검증은 단위 723개 통과 후 통합 테스트 도중 종료 코드 143으로 중단됐습니다. 신호의 출처는 확인하지 못했습니다. 통합 결과 파일은 생성되지 않았고 격리 자원 정리는 완료됐습니다(`.local/test-results/pla-test-runtime-686fddef7bcb4b6b8cd75792e9c99987/summary.json`).

동일한 실행 코드로 `bash scripts/check-runtime.sh`를 다시 실행해 753.762초에 종료 코드 0으로 완료했습니다. 단위 723개·통합 1,361개가 실패·오류·건너뛰기 없이 통과했습니다. 정적·형식 검사, HTTP 기동, DB 재연결, 컨테이너 재생성, 실제 백업·격리 복원, 손상된 백업 복원 시 롤백과 테스트 자원 정리를 확인했습니다. 최종 결과는 `.local/test-results/pla-test-runtime-d2bad6dcdaec4a6b80265f4d083e00b3/summary.json`입니다.

리뷰 후 한쪽 설정을 다시 불러올 때 모델 목록에서 빠진 모델의 자동 대체를 막고, 두 목적의 사용 가능 상태를 갱신하도록 수정했습니다. Chromium에서 단가 누락 시 직접 재선택, 키 제거 시 양쪽 상태 표시, 두 탭에서 두 목적 모두 변경 시 입력 보존과 덮어쓰기 차단을 검증했습니다. 같은 집중 명령으로 단위 723개와 통합 12개가 통과했습니다(`.local/test-results/pla-test-focused-44323a50f6574c2ebc295a056bd311c8/summary.json`).

리뷰 반영 후 `bash scripts/check-runtime.sh`는 753.056초에 종료 코드 0으로 완료됐습니다. 단위 723개·통합 1,364개가 실패·오류·건너뛰기 없이 통과했고 HTTP 기동, DB 재연결, 백업·격리 복원, 손상된 백업의 복원 실패 시 롤백과 자원 정리를 확인했습니다. 결과는 `.local/test-results/pla-test-runtime-b4cd413cf273485e9df236e4c72d9318/summary.json`입니다.

### 월 예산 원장 검증

2026-12-12에 [5-3a 비용 원장](design/llm-execution.md#5-3a-월-예산-원장)을 격리 PostgreSQL에서 검증했습니다. `0019_llm_budget`은 기존 시도를 보존하고 월 잠금·예약·정산 이력 테이블을 빈 상태로 추가합니다. 새 운영 설정은 없습니다. 입력 토큰 계산 요청과 유료 모델 실행은 연결하지 않았습니다.

```bash
bash scripts/check-tests.sh tests/integration/test_llm_budget.py tests/integration/test_llm_policies.py tests/integration/test_quiz_generation_requests.py tests/integration/test_grading_attempts_storage.py tests/integration/test_recovery_resume.py
```

첫 집중 실행에서 Ruff가 반환형 표기를 지적해 수정했습니다. 이어 새 출제 fixture가 같은 학습 단위를 두 번 사용해 6개가 실패했습니다. 두 번째 슬롯의 목표를 구분한 뒤 원장 테스트 7개가 통과했습니다. 사용량 불일치와 잘못된 메타데이터 등의 검사를 추가한 집중 실행에서는 정적·형식 검사와 단위 749개, 통합 115개(원장 9개 포함)가 실패·오류·건너뜀 없이 통과했습니다. 실행 시간은 65.082초이며 결과는 `.local/test-results/pla-test-focused-04d59c7ce8844b7a8556fae951119b8c/summary.json`에 기록했습니다.

리뷰 후 입력·출력 수량의 일부만 수신한 경우의 상한 검사, 늦게 확인된 과금 이상과 제공자 식별자 중복 방지를 보완했습니다. `bash scripts/check-tests.sh tests/integration/test_llm_budget.py`로 정적·형식 검사, 단위 751개와 통합 12개가 통과했습니다(24.105초, `.local/test-results/pla-test-focused-5e761f320f784dc48e563f6e7151edd4/summary.json`).

최종 `bash scripts/check-runtime.sh`는 664.564초에 종료 코드 0으로 완료했습니다. 단위 751개와 통합 1,379개가 실패·오류·건너뜀 없이 통과했습니다. HTTP 상태, DB 재연결, 컨테이너 재생성 후 데이터 유지, 백업·격리 복원과 손상된 백업 복원 실패 시 롤백을 확인했습니다. 결과는 `.local/test-results/pla-test-runtime-6166a7b23a4141a5ba0d110eb5e299a0/summary.json`에 기록했습니다.

잔액 경합, 재시도·늦은 정산·월 변경, 복원 후 비용 보류와 기존 이력 보존을 확인했습니다. 복원 준비 후에는 학습 작업 재개와 별개로 새 비용 예약이 차단됩니다. 비용 보류 해제 절차는 5-3b에서 구현합니다. 운영 DB 적용, 실제 토큰 계산·유료 호출·청구 검증은 수행하지 않았습니다.

### 복원 후 비용 대조 검증

2026-12-12에 `0020_llm_reconciliation`과 로컬 `reconcile-costs` 명령을 격리 PostgreSQL에서 검증했습니다.

```bash
bash scripts/check-tests.sh tests/integration/test_llm_reconciliation.py tests/integration/test_llm_budget.py tests/integration/test_recovery_resume.py tests/integration/test_knowledge_recovery.py
```

첫 집중 검증에서 Ruff가 지적한 CLI 안내 문구 길이를 수정했습니다. 새 테스트가 이미 등록한 출제 시도의 복구 ID를 변경하려다 DB 이력 보호 제약에 거부되어, 생성 시 올바른 ID를 지정하도록 테스트를 수정했습니다. 리뷰 전 집중 검증은 정적·형식 검사, 단위 751개와 통합 67개가 실패·오류·건너뜀 없이 통과했습니다(50.994초, `.local/test-results/pla-test-focused-72d0023051c64a1986bcaa38f7f00f29/summary.json`).

실제 TTY의 취소·승인, 작업 재개와 비용 확인 분리, 백업 월 이전 미확정 시도와 빈 달, 잔액 경계, 중복·동시 승인, 늦은 응답, 부분 실패 롤백과 반복 복원을 확인했습니다. 이 실행은 전체 기반 검증, 운영 DB 적용, 외부 청구서 확인이나 유료 호출을 포함하지 않습니다.

리뷰에서 [Issue #108](https://github.com/maeng0830/personal-learning-app/issues/108)의 재복원 기간 보존, 추가 과금 이상 처리와 월별 일괄 집계를 보완했습니다. 수정 전 새 테스트에서 복원 준비의 백업 월 인자 누락과 승인 후 늦은 응답의 `SETTLEMENT_CONFLICT`를 확인했습니다. 수정 중 Ruff의 줄 길이와 import 정렬 지적을 해결했습니다. 위 집중 명령으로 정적·형식 검사, 단위 751개와 통합 71개가 통과했습니다(57.342초, `.local/test-results/pla-test-focused-d767e6744b3b46108d04d1d83bed0f9f/summary.json`). 기존 비용 이벤트의 마이그레이션, 이력 손실이 발생하는 다운그레이드 거부, 미승인 상태의 재복원, 같은 응답과 새 과금 이상 구분, 25개월 합계의 단일 집계 쿼리를 검증했습니다.

최종 실행 코드로 `bash scripts/check-runtime.sh`를 실행했습니다. 692.913초에 종료 코드 0으로 완료했으며 단위 751개·통합 1,388개가 실패·오류·건너뜀 없이 통과했습니다. HTTP 상태, DB 재연결, 컨테이너 재생성 후 데이터 보존, 백업·격리 복원과 TTY에서 백업 월을 입력한 반복 복원 준비, 작업 재개와 재계산, 잘린 백업 복원 실패 시 롤백과 원본 DB 접근을 확인했습니다. 결과는 `.local/test-results/pla-test-runtime-092f6809b7de4eb58b3ed763f790349e/summary.json`에 기록했습니다. 운영 DB 적용, 실제 제공자 전송과 청구 검증은 수행하지 않았습니다.

### OpenAI 실행기와 월 예산 표시 검증

2026-12-12, [Issue #112](https://github.com/maeng0830/personal-learning-app/issues/112)의 [실행 경로](design/llm-execution.md#5-4-실행기-연결)를 가짜 키와 모의 HTTP로 검증했습니다. 검토 후 집중 검증에서 단위 752개·통합 105개가 통과했습니다. 계산 결과 유실·부분 공개·채점 원본 보존, 예산 보류와 당일 POST 재개, 비용 대조 중 호출 차단, 기동 후 재시도와 근거 철회, 설정이 없던 답변의 복원 후 최종 미채점을 확인했습니다.

처음 두 전체 실행은 단위·통합 검사 통과 후 테스트 DB 재시작 대기 60초를 초과했습니다. 두 번째 실행에서 PostgreSQL 종료 직후 재기동 시 데이터 디렉터리 동기화와 60초째 정상 전환을 확인했습니다. 테스트 DB 재기동 대기만 최대 120초로 늘리고 테스트용 상태 확인 횟수도 맞췄습니다.

최종 `bash scripts/check-runtime.sh`는 698.659초에 종료 코드 0으로 완료했습니다. 정적 검사와 프론트엔드 빌드, 단위 752개·통합 1,406개가 통과했습니다. HTTP, 앱 재시작 없는 DB 재연결(중단 포함 66.188초), 백업·격리 복원과 작업 재개, 손상된 백업의 롤백을 확인했습니다. 결과는 `.local/test-results/pla-test-runtime-18f106d9fcc9492e83a23c988f5fff65/summary.json`에 기록했습니다. 운영 DB 변경, 실제 OpenAI 전송·과금·품질 평가와 개인 Vault 연동은 수행하지 않았습니다.

### 검토 파일과 수정 승인 검증

2026-12-12, [Issue #114](https://github.com/maeng0830/personal-learning-app/issues/114)의 검토용 export와 승인 API를 합성 자료로 검증했습니다. 첫 집중 검증에서 활성 scope의 경로를 직접 바꾸려던 테스트가 기존 계약에 따라 409로 거부됐습니다. 비활성화와 재활성화로 설정 버전을 변경하는 시나리오로 수정한 뒤 단위 752개와 통합 76개가 통과했습니다. 최신 FULL 불일치, 중복 수입, 제안 교체, 보류·이의 제기 이력, 동시 승인·요청 단건 보존과 이력 손실을 일으키는 다운그레이드 거부를 확인했습니다.

최종 `bash scripts/check-runtime.sh`는 716.814초에 종료 코드 0으로 완료했습니다. 단위 752개·통합 1,416개와 HTTP, 앱 재시작 없는 DB 재연결, 백업·격리 복원, 손상된 백업 롤백이 통과했습니다. 결과는 `.local/test-results/pla-test-runtime-8b562e2435df44a98d55cb996b0e89d6/summary.json`에 기록했습니다. 실제 Vault와 원본 수정, 외부 실행 및 재검증은 수행하지 않았습니다.

### 로컬 정정 연동 검증

2026-12-12, [Issue #116](https://github.com/maeng0830/personal-learning-app/issues/116)의 승인 요청 내보내기와 결과 수입을 합성 자료로 확인했습니다. 검토 후 집중 검증에서 단위 752개와 통합 88개가 통과했습니다. 동일 노트의 순차 전달과 hash 충돌, 중복·지연 결과와 부분 실패, 최신 지식 변경 뒤 재전달 차단, 실행 결과와 FULL 도착 순서, 검증·hash 불일치 시 동기화 대기를 확인했습니다.

최종 `bash scripts/check-runtime.sh`는 721.878초에 종료 코드 0으로 완료했습니다. 단위 752개·통합 1,428개와 HTTP, DB 재연결, 백업·격리 복원과 손상된 백업 롤백까지 통과했습니다. 결과는 `.local/test-results/pla-test-runtime-6d5f7edbbdb44e49b2216a1875df88ce/summary.json`에 기록했습니다. 실제 Vault 실행자의 적용·재검증과 사용자 학습 편입은 검증하지 않았습니다.

### 검토함 화면 검증

2026-12-12, [Issue #119](https://github.com/maeng0830/personal-learning-app/issues/119)의 검토함을 격리 PostgreSQL과 Chromium에서 확인했습니다. 최초 빌드에서 결정 이력의 요청 상태 타입 오류를 수정했습니다. 최종 집중 검증에서 정적 검사·빌드, 단위 752개와 관련 통합 29개가 통과했습니다. 375px 화면, 두 탭 간 수정안 변경, 재확인, 보류·이의 제기, 승인 후 실행 대기부터 새 FULL 대조까지의 상태와 출제 요청이 없음을 확인했습니다. 실제 Vault·LLM은 사용하지 않았습니다. 로컬 전체 검증 대상에 해당하지 않아 전체 검증은 PR CI에서 확인합니다.

### 정정 후 학습 승인 검증

2026-12-12, [Issue #121](https://github.com/maeng0830/personal-learning-app/issues/121)의 Claim별 학습 승인과 기존 출제·무효화 경로를 검증했습니다. 첫 집중 검증에서 복제한 근거 ID와 이전 스키마의 첫 지식 가져오기 문제를 수정했습니다. 다른 세션의 승인 전에 읽어 둔 차단 정보 때문에 비활성화 후 재등장한 지식이 다시 허용되는 경우를 재현하고, 잠금 후 최신 값을 다시 읽도록 수정했습니다. 최종 집중 검증에서 단위 752개와 통합 95개가 통과했습니다.

`bash scripts/check-runtime.sh`는 단위 752개, 통합 1,439개와 HTTP·DB 재연결, 백업·격리 복원·복원 실패 롤백까지 종료 코드 0으로 완료했습니다. Chromium에서 답변 제출 후 지식 차단과 정정, 별도 학습 승인을 거쳐도 답변은 보존되고 과거 점수는 제외됨을 확인했습니다. 백업 검사는 기존 합성 데이터로 진행했으며 실제 운영 DB 업데이트, 실제 Vault·유료 모델 호출은 수행하지 않았습니다.

### 운영 중지와 복원 점검 검증

2026-12-12, [Issue #123](https://github.com/maeng0830/personal-learning-app/issues/123)의 수동 백업과 격리 복원 절차를 가상 데이터로 검증했습니다. 집중 검증에서 스크립트의 줄 길이 오류를 고친 뒤 단위 752개와 관련 통합 72개가 통과했습니다. [기준 브랜치 CI](https://github.com/maeng0830/personal-learning-app/actions/runs/48972356247)에서 재전송 요청이 기록되기 전에 두 요청을 비교해 실패한 브라우저 테스트는 결과 표시와 요청 수 확인 후 비교하도록 수정했습니다. 최종 집중 검증에서 단위 752개와 관련 통합 57개가 통과했습니다.

`bash scripts/check-runtime.sh`는 787.477초에 종료 코드 0으로 완료했습니다. 단위 752개와 통합 1,440개, HTTP·DB 재연결, 앱 중지·백업·재개 후 로그인 유지, 새 DB 복원, 손상된 덤프 롤백과 원본 DB 접근이 통과했습니다. 복원본에서 작업·비용 조회가 데이터를 바꾸지 않고 재개·재계산 뒤에도 정정 결과·학습 승인과 비용 원장이 보존됐습니다. 미확정 예약 0.06 USD를 가상 증빙으로 0.02 USD로 확인하고 월별 차액 0.10 USD를 별도 반영한 뒤 다시 실행해도 중복 반영되지 않았습니다. 운영 DB 업데이트·보관본 정리·Windows 재부팅·실제 Vault와 유료 API 연동은 수행하지 않았습니다.

### 운영 앱 업데이트와 로그인 확인

2026-12-12에 운영 앱을 `3d3632c`로 업데이트했습니다. 앱을 중지하고 전체 DB 덤프의 권한과 읽기 가능 여부를 확인했습니다. 기존 DB 컨테이너와 볼륨을 유지하면서 `0003_login_limits`에서 `0024_correction_study`까지 적용했고, 적용 직전과 직후의 관리자·세션·로그인 시도 제한 기록이 일치했습니다. 운영 덤프를 별도 DB에 복원하는 점검은 이번에 수행하지 않았습니다.

Windows와 WSL에서 `/history`, `/health/live`, `/health/ready`, `/api/v1/auth/session`이 모두 HTTP 200을 반환했습니다. 사용자가 브라우저 로그인을 확인했고 서버에서도 활성 세션을 확인했습니다. 외부 전송은 비활성 상태였고 학습 세션·출제 및 채점 작업·호출 시도·비용 예약은 모두 0건이었습니다.

Windows 시작 폴더의 Ubuntu 22.04 바로가기, WSL의 systemd 설정, Docker 서비스의 자동 시작과 실행 상태, 앱·DB의 `unless-stopped` 정책을 확인했습니다. **업데이트 후 재부팅 검증은 남아 있습니다.** 이번 두 점검에서 Windows 부팅 시각과 WSL 커널 부팅 ID는 같았습니다.

다음 Windows 재부팅 때 아래 순서로 점검합니다.

1. Windows 로그인 후 WSL·터미널·개발 도구를 열기 전에 브라우저에서 [학습 이력](http://localhost:18080/history)을 엽니다. 접속 성공 여부와 재로그인 필요 여부를 구분해 기록합니다. 세션이 만료됐다면 다시 로그인합니다.
2. 자동 기동 결과를 확인할 때까지 수동으로 서비스를 시작하지 않습니다. Windows 부팅 시각과 WSL 커널 부팅 ID, Docker 상태·컨테이너 시작 시각·DB 볼륨, 준비 응답을 이전 기록과 대조합니다. 기동만으로 새 출제 작업·호출 시도·비용 예약이 발생하지 않았는지 확인합니다.
3. 터미널과 WSL을 사용하는 개발 도구를 모두 닫은 뒤 브라우저에서 학습 이력을 새로고침해 접속이 유지되는지 확인합니다.

### 복습과 정정 진행 확인

학습 이력에서 날짜별 제출 수와 채점 대기·미채점 여부를 확인합니다. 학습 현황에서는 복습 예정일이 된 내용과 확신도 3~4로 답했다가 틀린 내용을 먼저 봅니다. 한 개념도 학습 목표별로 따로 집계하며 같은 항목이 여러 목록에 나타날 수 있습니다. 재계산 중에는 이전 결과가 표시됩니다. 숙련도와 ID는 **학습 기록 상세**, 버전은 **계산 기준과 버전**에서 확인합니다.

검토함에서 대상 노트, 원문과 교체 문구를 확인하고 수정 여부를 결정합니다. **수정 승인** 후에는 별도로 Vault 작업을 진행하고 적용 결과와 최신 지식을 가져와야 합니다. 적용 확인 후에도 **학습 범위에 추가**에서 현재 내용과 근거를 하나씩 확인하고 승인합니다.

### 화면에서 발행본 가져오기

**자료 동기화**(`/knowledge/sync`)에서 등록한 범위의 최근 반영 내역을 확인합니다. **최신 발행본 찾기**는 해당 범위의 기본 폴더와 `reviews/`, `results/`에서 각각 완료 표식(`.meta.json`) 수정 시각이 가장 늦은 ID를 확인합니다. 동률이면 ID 내림차순으로 선택합니다. 파일을 다시 복사하면 수정 시각이 달라지므로 발행 결과의 ID도 비교하세요. 최신 표식의 본문이나 해시를 검증할 수 없으면 이전 자료를 대신 제안하지 않습니다. 후보를 조회하거나 선택해도 반영되지는 않습니다.

1. 후보를 선택하거나 종류와 발행본 ID를 직접 입력하고 **학습 자료 가져오기**를 누릅니다. 새 반영과 이미 반영된 자료를 구분하고 최근 반영 내역에서 추가·수정·제외 수를 확인합니다. 정상 동기화 전까지 새 출제가 보류될 수 있습니다.
2. 수정 제안과 정정 결과가 있으면 종류별로 가져옵니다. 여러 건이면 나머지 ID는 직접 입력합니다. 검토함에서 적용 대기·실패·재검증 결과를 확인하고 학습 편입은 따로 승인합니다.
3. 범위 설정은 고급 항목에서 관리합니다. 경로를 바꾸기 전에 사용을 중지하고 발행 루트 기준 상대 경로를 저장합니다. 다른 창에서 먼저 변경했다면 최신 설정을 확인합니다.

관리자 전용 `GET /api/v1/knowledge/scopes/{scope_key}/candidates`는 파일을 검증하고 ID 또는 오류만 반환합니다. 가져오기 시 기존 검증을 다시 수행합니다. `POST /api/v1/knowledge/correction-results`는 본문에 `manifest_id`만 받아 로컬 수신 명령과 같은 검증과 중복 방지를 거칩니다. 관리자 변경 요청에는 Origin과 CSRF 검사가 필요합니다. 읽기 전용 발행 폴더와 기존 토큰 권한은 유지합니다.

### 모델 목록 확인

**LLM 설정 → 모델 목록 업데이트**를 누를 때만 서버에서 OpenAI 모델 목록을 확인합니다. [키와 프로젝트 역할](https://developers.openai.com/api/docs/guides/rbac)에 모델 목록 읽기 권한이 모두 필요합니다. 권한이 없거나 연결에 실패하면 기존 선택과 마지막 성공 목록을 유지합니다. 서버 키를 바꾼 뒤에는 다시 확인하세요.

**모델별 선택 조건 보기**에서 접근 확인이 필요한 모델과 지원 종료, 호환성·단가 확인이 필요한 모델을 구분합니다. 확인된 목록에서 사라진 모델은 저장된 설정에 남아 있어도 새로 선택할 수 없습니다. 출제와 채점 모델을 직접 지정해 저장하세요. 모델 갱신으로 월 10달러 한도나 등록 단가가 바뀌지 않습니다.
