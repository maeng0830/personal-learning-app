# 퀴즈·학습 루프 상세 설계

이 문서는 검증된 지식을 **오늘의 문제 → 답변 저장 → 채점 → 숙련도·복습 일정 → 다음 출제**로 연결하는 4단계 설계 초안입니다. [아키텍처](../architecture.md)의 학습·인증·실행·비용 정책을 데이터, 상태 전이, API와 트랜잭션으로 구체화합니다. [지식 가져오기 설계](knowledge-sync.md)의 identity·불변 버전·출제 게이트를 재사용합니다.

**기준일: 2026-12-12. 상태: 주요 정책 확정·순수 학습 계산·LLM 계약/대역과 학습 identity·세션/생성 작업·슬롯/비공개 문항/근거·답변 원본·주관식 채점 작업 등록/복원 보류·불변 채점 결과·학습 이벤트/version·replay 작업 등록/복원 보류 구현입니다.** 아래 8.4의 계산 코드, 2.1의 요청·출력 검증 및 개발·테스트 대역, 3.3의 Learning Unit·Recipe 저장, 3.4의 날짜별 세션·생성 작업 등록/조회와 복원 보류, 3.5의 슬롯·비공개 문항·전체 근거와 3.6의 답변 원본·접수 순번과 3.7의 주관식 채점 작업 등록/복원 보류와 3.8의 불변 채점 결과와 3.9의 학습 이벤트/version 저장과 3.10의 replay 작업 등록/복원 보류를 구현했습니다. 3.11의 학습 projection DB 저장 기반·3.12의 replay 점유/입력 확보와 3.13의 전체 계산·최종 게시 내부 서비스와 3.14의 생성 작업 점유/lease 제어와 3.15의 생성 요청/시도 영속화와 3.16의 현재 출제 조건·대역 호출/비공개 초안 저장과 3.17의 재시도 판정·영속 예약과 3.18의 생성 결과 마감·기한 종료와 3.19의 저장 전 품질 실패·재시도 연결과 3.20의 생성·replay 영속 실행기·앱 수명주기 연결을 추가했습니다. 3.21의 import 의존 문항 무효화·학습 제외/replay·현재 사용 게이트도 연결했습니다. 3.22의 후보/Recipe 선정·Today/공개 문항 조회 API를 연결했습니다. 3.23의 제출/결과 API·주관식 채점 실행과 학습/진행 반영도 연결했습니다. 3.24의 Today·풀이·결과 UI도 연결했습니다. 3.25의 이력·게시된 학습 현황 API와 화면, 3.26의 로컬 복원 재개 CLI를 연결했습니다. 3.27의 날짜·장애·복원·브라우저 전체 루프를 대역으로 검증했습니다. 실제 제공자/비용·모델 품질·실제 Vault와 전체 운영 실사용은 후속 범위입니다. 1~3단계에서 검증한 인증·지식 API와 구분합니다.

전체 흐름은 다음과 같습니다.

```text
실제 오늘 화면 진입
  → GET: 상태와 가능한 동작만 조회
  → 필요한 경우 POST: 당일 세션·작업·선정 입력 저장
  → 앱 내부 실행기: DB 점유 → 연결 반환 → 대역 실행 → 최종 검사·공개
  → POST: 답변·확신도·접수 순번 저장, 객관식 판정 또는 주관식 작업 등록
  → 채점 결과 저장 → 학습 입력 이벤트 등록 → replay 결과의 원자적 게시
  → 결과·복습 현황 조회, 다음 날짜의 선정에 반영
```

## 1. 결정 상태와 범위

| 구분 | 내용 |
|---|---|
| 기존 확정 정책 | 관리자 세션·Origin/CSRF, 하루 기본 객관식 3개+주관식 1개, GET/생성 POST 분리, 제출 우선 저장, 현재 Claim 게이트, 서버 접수 순서 replay, 부분 출제, 무효 문항 교체 없음을 유지합니다. |
| 이번 선택 확정 | 확신도는 숙련도 갱신의 가중치로 사용하지 않습니다. 오개념 위험·복습 우선순위에 사용하며 정답이나 채점 점수를 대체하지 않습니다. |
| 이번 선택 확정 | 복습 예정일이 된 단위를 우선하고, 부족하면 검증된 학습 범위의 다른 단위로 보충합니다. 근거·최근 노출·중복 제한을 통과하지 못하면 부분·0문항을 허용합니다. |
| 이번 선택 확정 | DB 복원 후 미완료 작업을 보류하고 로컬 복구 CLI의 조회·명시적 재개 절차를 거칩니다. 과거 생성·최종 미채점은 부활시키지 않으며 당일 생성은 오늘 화면 POST에서만 재개합니다. |
| 이번 선택 확정 | 생성 작업 등록 후 고정 근거 중 일부라도 영구 무효가 되면 추가 생성 없이 완성된 안전 문항만 부분 공개하고 없으면 당일 0문항으로 종료합니다. 같은 날짜 재선정/새 배치/한도 초기화는 없으며 원래 요청·횟수를 보존합니다. 등록 전 후보가 없던 경우에는 동기화 후 시작할 수 있습니다. |
| 이번 선택 확정 | 지연 채점·문항 무효화 시 전체 유효 응답을 원래 서버 접수 순서로 재계산하고 모든 학습 단위·Recipe 상태를 함께 게시합니다. 과거 난도·알고리즘/설정 입력은 보존하며 재채점하지 않습니다. |
| 이번 선택 확정 | 복습 간격은 초기 1일, 정답은 기존 간격의 두 배로 최소 2일·최대 30일, 부분 정답은 절반을 내림해 최소 1일, 오답은 1일입니다. 답변 접수 시각을 기준으로 계산하며 미채점·무효 응답은 제외합니다. |
| 이번 선택 확정 | 숙련도는 초기 theta=0, 갱신 계수 0.15, 범위 -3~3의 점수·난도 비교식으로 계산합니다. 확신도는 가중치로 쓰지 않으며 미채점·무효 응답은 계산에서 제외합니다. |
| 이번 선택 확정 | 같은 학습 단위의 최근 유효 답변 최대 5개에서 확신도 3·4인 0점 답변 수를 고확신 오답 수로 셉니다. 복습 우선순위에 사용하며 숙련도·복습 간격에 추가 가중치나 감점을 적용하지 않습니다. |
| 이번 선택 확정 | 객관식·주관식을 합쳐 같은 학습 단위 `(vault_id, concept_id, objective)`는 하루 최대 1문항만 출제합니다. 같은 개념이라도 학습 목표가 다르면 별도 단위이며, 후보가 부족해도 중복으로 채우지 않습니다. |
| 이번 선택 확정 | 이미 평가한 학습 단위를 보충 후보로 쓸 때는 같은 단위의 마지막 문제 공개 후 최소 24시간이 지나야 합니다. NEW·복습 예정일 도래 후보는 이 제한에서 제외하며 하루 1문항 제한은 모두 유지합니다. |
| 이번 선택 확정 | 출제 유형별 Recipe 보정은 숙련도와 같은 기대 점수 오차에 계수 0.05를 적용하고 누적 범위를 -1~1로 제한합니다. 기존 문항의 난도·점수는 유지하고 보정값은 앞으로 생성할 문항에 사용합니다. |
| 이번 선택 확정 | 학습 데이터를 변경하는 짧은 DB 구간은 `learning_control` 단일 행 잠금으로 직렬화합니다. 외부 LLM 호출 대기·전체 replay 계산 중에는 이 잠금과 DB 연결을 유지하지 않습니다. |
| 이번 선택 확정 | 초기 문항 난도는 형식·학습 목표·추론 깊이·맥락 복잡도의 기본표와 Recipe 보정값을 합산해 -3~3으로 제한합니다. 생성 시 난도·기본표/Recipe 버전을 고정하며 LLM의 자기평가로 덮어쓰지 않습니다. |
| 이번 선택 확정 | 하루 기본 구성은 객관식 복습·약점 보완·도전 각 1개와 주관식 회상/설명 1개입니다. 목표 난도는 숙련도 대비 복습 -0.4, 약점 보완·주관식 0, 도전 +0.3입니다. 안전한 후보가 부족하면 형식·중복 제한을 지키며 부분 출제합니다. |
| 이번 선택 확정 | 정규화한 질문·보기 내용이 같은 문항은 동일 세션 안에서 중복 공개하지 않고 마지막 공개 후 30일 동안 재출제하지 않습니다. 같은 개념의 다른 문항은 기존 학습 단위·근거·노출 제한을 통과하면 출제할 수 있습니다. |
| 이번 선택 확정 | 주관식 형식/점수 오류는 즉시 최종 FAILED·NULL이며 통신 오류만 최초 포함 최대 3회 재시도합니다. 원본과 시도를 보존하고 자동 재채점하지 않습니다. |
| 검토할 구현 제안 | 나머지 선정 규칙, 0문항 종료 상태와 작업 lease 값을 아래와 같이 제안합니다. 구현 전에 검토하며 검증된 통계 상수로 취급하지 않습니다. |

4단계는 개발·테스트 대역으로 영속화·동시성·UI 흐름을 검증합니다. 실제 OpenAI adapter, 목적별 설정 화면, 가격·비용 예약/정산은 5단계이며 검토함·정정 전달·앱 학습 승인 UI는 6단계입니다. 고급 IRT/FSRS, 수동 재채점, 무효 문항 대체, 범용 Agent 실행과 새 외부 서비스는 추가하지 않습니다.

4단계에도 지식 import가 이미 사용한 문항을 안전하게 차단하고 학습 효과를 제외하는 내부 연결은 필요합니다. 이 경계를 6단계까지 미루고 잘못된 문항을 계속 사용하는 중간 구현을 만들지 않습니다. 6단계는 이 연결에 검토·승인·외부 결과 계약을 붙입니다.

## 2. 개발용 대역과 실행 경계

`LearningLlmClient`는 Python Protocol로 `generate_quiz(request)`와 `grade_subjective(request)` 두 작업을 제공합니다. 요청에는 목적·논리 요청 ID·입력 snapshot이 있고, 결과는 검증할 문항/채점 데이터와 usage 또는 정규화된 오류입니다. 생성·채점·학습 계산을 한 LLM 호출로 합치지 않습니다.

- 운영 조립 경로에는 대역을 등록하지 않습니다. 운영에서 실제 제공자/두 목적 설정이 준비되지 않았으면 `NOT_CONFIGURED`로 신규 출제를 막고 기존 조회는 유지합니다.
- 개발·테스트 앱 생성 시 대역과 실행 설정을 명시적으로 주입합니다. `APP_ENV=development/test`만으로 자동 활성화하거나 환경변수·운영 DB의 `provider=fake`로 선택하지 않습니다. 운영 환경의 주입은 오류로 거부합니다.
- 테스트 UI에는 개발용 대역이라는 표시를 합니다. 가짜 지식·문항·답변은 별도 테스트 DB에서만 사용합니다. 관리자·학습 데이터·LLM 정책의 운영 기본값을 seed하지 않습니다.
- 대역도 정상·부분·품질 오류·일시 오류·불확실 채점·응답 지연·비용 차단 시나리오를 반환합니다. 무료 대역이라는 이유로 실제 제공자가 우회할 수 있는 경로를 만들지 않습니다.
- 4단계의 비용 허용/차단은 명시적 테스트 입력입니다. 실제 가격표·월 비용 원장·유료 호출을 흉내 내어 운영 보장이 완료됐다고 표시하지 않습니다. 5단계는 같은 작업 경계에 실제 예약·시도 기록을 연결합니다.

영속 작업은 기존 FastAPI 프로세스의 lifespan에서 시작한 실행 루프가 처리합니다. 별도 상시 서비스·Redis·Celery는 추가하지 않습니다. 프로세스 시작은 이미 등록된 허용 작업과 날짜 정리만 복구하며, 새 생성 job을 만들지 않습니다. DB 복원 준비로 보류된 작업은 기동·lease 만료·새 FULL 반영만으로 자동 회수하지 않고 9.3의 로컬 재개 절차를 거칩니다. 종료 시 새 점유를 멈추고 진행 중 작업은 종료 대기 또는 lease 만료로 회수합니다. 메모리 큐가 작업의 원본 저장소가 되어서는 안 됩니다.

### 2.1 구현한 LLM 계약

[learning_llm.py](../../backend/src/personal_learning_app/learning_llm.py)는 비동기 `LearningLlmClient` Protocol, 불변 Pydantic 요청/결과와 공통 출력 검증을 제공합니다. 호출자는 먼저 현재 출제 게이트를 통과한 입력을 선정하고 고정해야 합니다. 이 모듈은 DB 권한·현재 유효성·중복 문항·비용 예약을 판정하지 않으며, 검증 성공만으로 문항을 공개하거나 학습 상태를 변경하지 않습니다.

| 계약 | 구현 내용 |
|---|---|
| 공통 요청 | `schema_version=1`, 논리 `request_id` UUID, `prompt_version`, 두 목적 중 하나를 고정합니다. 비밀 키나 임의 제공자 설정 필드를 받지 않습니다. |
| 생성 요청 | 한 호출의 슬롯 1~4개입니다. 슬롯 번호는 양의 정수이고 번호·학습 단위가 중복될 수 없습니다. 각 슬롯의 단위·Recipe·서버 계산 난도와 Claim 1~8개를 고정합니다. 이 상한은 하루 총 문항 수 정책이 아닙니다. 재시도는 탈락 슬롯만 요청할 수 있습니다. |
| 근거 snapshot | `ClaimContext`에 Vault ID·import UUID와 기존 불변 `Claim` 모델을 넣습니다. Claim의 본문·한정 조건·내용 hash·검증 revision·근거를 보존하고 슬롯과 Vault·개념이 같은지 검사합니다. 출력이 일부 Claim만 인용해도 요청에 제공한 모든 Claim을 필수 의존성으로 보관해야 합니다. |
| 생성 출력 | `schema_version=1`, `items` 배열입니다. 각 문항은 슬롯 번호·형식·질문·해설·허용 Claim ID·`self_check_passed=true`를 요구합니다. MCQ는 서로 다른 ID/본문의 보기 4개와 그중 정답 하나, 주관식은 배점 합계 3의 rubric을 요구합니다. LLM이 난도 필드를 추가하면 거부합니다. |
| rubric | 고유 criterion ID와 필수 key point를 나타내는 설명·양의 정수 배점으로 1~3개 항목을 만들고 합계 3을 검사합니다. 최대 점수와 정답 예시도 필수입니다. |
| 채점 요청 | 저장된 item/response UUID·학습 단위·원본 질문/rubric·원본 Claim 전체·답변을 고정합니다. 답변의 공백을 임의 변경하지 않습니다. 제출 API의 정규화는 영속화 전에 처리할 후속 구현입니다. |
| 채점 출력 | `GRADED`는 원래 rubric의 모든 항목을 정확히 한 번 평가하고 항목별 허용 배점·합계와 정수 점수 0~3을 검사합니다. `UNCERTAIN`은 점수 NULL·빈 평가 배열·불확실 사유를 요구합니다. feedback·오류 주장 배열도 보존합니다. 미채점을 0점으로 대체하지 않습니다. |
| usage·오류 | 검증된 음이 아닌 정수 토큰 수 또는 `usage=None`을 반환합니다. 알 수 없는 사용량을 0으로 만들지 않습니다. `LearningLlmError`는 허용 코드와 선택적 정수 `retry_after_seconds`만 담고 제공자 본문·답변·키를 넣지 않습니다. |

문항 식별이 가능한 출력 오류는 슬롯별 `INVALID_ITEM` 또는 `MISSING_ITEM`으로 반환해 정상 문항을 보존합니다. 예를 들어 슬롯 1은 정상, 2는 잘못된 rubric, 3은 누락이면 문항 1과 실패 `(2, INVALID_ITEM)`, `(3, MISSING_ITEM)`을 반환합니다. 반면 알 수 없는/중복 슬롯 번호·잘못된 envelope/schema·strict JSON 위반은 대응이 모호하므로 전체 `INVALID_OUTPUT`입니다. 공통 JSON 파서는 지식 export와 재사용하며 중복 키·NaN/Infinity·NUL·잘못된 UTF-8을 거부합니다. 지식 export는 기존처럼 실수도 파싱 단계에 거부합니다. LLM 응답은 실수를 파싱하되 정수 필드에서 엄격히 거부하며, 문항 내부의 실수 배점이나 불필요한 난도 필드 때문에 다른 정상 슬롯까지 버리지 않습니다. 예를 들어 슬롯 2의 rubric 배점이 `1.5`나 `1.0`이면 슬롯 2만 `INVALID_ITEM`입니다. envelope/schema·슬롯 번호의 실수는 전체 `INVALID_OUTPUT`이며 정수 점수에 bool·숫자 문자열도 허용하지 않습니다.

구현한 기술 상한은 질문/주관식 답변 각각 4,000 코드 포인트, 보기·항목 설명/feedback·불확실 사유 각각 1,000자, 해설·전체 rubric·전체 feedback 각각 8,000자입니다. 전체 rubric은 직렬화 JSON 문자 수를 기준으로 제한합니다. 답변은 추가로 UTF-8 16 KiB, 직렬화된 전체 요청 snapshot은 UTF-8 1 MiB, 원시 출력 JSON은 512 KiB로 제한합니다. 크기 초과 출력은 `OUTPUT_TOO_LARGE`입니다. 실제 제공자의 wire 요청·응답 제한과 토큰/가격 상한은 5단계에서 별도로 적용합니다. 자체점검 true와 구조 검사 통과는 의미적 정답성의 보장이 아닙니다.

### 2.2 대역 구성과 후속 연결

[learning_llm_testing.py](../../backend/src/personal_learning_app/learning_llm_testing.py)의 `ScriptedLearningLlmClient`는 명시한 `ScriptedStep` 순서만 실행합니다. 각 step은 목적·논리 요청 ID와 응답 bytes 또는 정규화 오류 중 하나를 요구합니다. 응답도 실제 adapter와 같은 검증 함수를 거칩니다. 정상·부분·품질 오류·불확실 채점, `TRANSIENT_ERROR`·`RATE_LIMITED`·`TIMEOUT`·`BUDGET_UNAVAILABLE`·미설정/영구 오류를 테스트할 수 있습니다. 오류는 재시도를 직접 실행하지 않습니다.

호출한 step은 대기 전에 소비하며 선택적 `asyncio.Event`로 지연·해제·취소를 재현합니다. 취소됐다고 step을 되돌리거나 결과를 자동 재생성하지 않습니다. 다른 목적/ID 요청은 step을 소비하지 않고 `UNEXPECTED_REQUEST`, 시나리오 소진은 `SCRIPT_EXHAUSTED`를 반환합니다. 진단 기록에는 목적·요청 ID만 남기며 입력 본문은 기록하지 않습니다. 실제 작업의 회수·늦은 결과 거부·통신 횟수·비용 원장은 후속 영속 실행기에서 검증합니다.

개발·테스트의 앱 factory에 `create_app(settings, frontend_dist, learning_llm=client)`로 명시적으로 주입할 수 있습니다. 기본값은 None이며 `APP_ENV` 변경이나 임의 `LEARNING_LLM_PROVIDER=fake` 환경변수로 생성되지 않습니다. 운영에서는 `is_fake` 같은 객체 표시와 관계없이 이 수동 주입 경로를 DB 생성 전에 거부합니다. 기동·기존 화면/health 조회로 대역을 호출하지 않습니다. 현재는 퀴즈 route·실행기·테스트 UI가 없어 운영의 `NOT_CONFIGURED` 응답과 개발용 화면 표시는 아직 제공하지 않습니다. 실제 제공자/모델 설정·조립·SDK·프롬프트와 비용 예약은 5단계에서 연결합니다.

## 3. 데이터와 불변 입력

### 3.1 최소 모델 제안

모든 ID는 UUID를 기본으로 하며 단일 관리자에 대한 불필요한 다중 사용자 테이블을 만들지 않습니다. 지식 FK는 기존 `(vault_id, concept_id/claim_id)`와 import ID를 사용합니다. DB 시각은 UTC `TIMESTAMPTZ`, 날짜 경계는 `Asia/Seoul`입니다. 필요한 테이블만 각 구현 PR에서 migration으로 추가합니다.

| 모델 | 핵심 필드·제약 |
|---|---|
| `learning_units` | UUID, `vault_id`, `concept_id`, `objective`; `UNIQUE(vault_id, concept_id, objective)`. 원본 identity를 유지하며 scope 이동·새 import로 과거 상태를 덮어쓰지 않습니다. |
| `generation_recipes` | UUID, 형식·목표·추론 깊이·맥락 복잡도·prior 설정 version; 같은 구성/version UNIQUE. 초기에는 문항당 주 학습 단위 하나이며 cross-concept 출제는 후속 확장입니다. |
| `learning_control` | 기술용 단일 행 `id=1`, `next_receipt_seq`, `source_version`, `published_source_version`, `recovery_epoch`, `recovery_required`, `projection_rebuild_required`. 짧은 쓰기 직렬화·접수 순번·projection 게시·복원 보류 기준입니다. 개인 지식/LLM 설정 seed가 아닙니다. |
| `daily_sessions` | UUID, `session_date UNIQUE`, 해당 날짜 다음 날 00:00 Asia/Seoul의 불변 `deadline_at`, 사용자 진행 `status`, `generation_status`, 계획 문항 수, `published_at`, 종료 시각/사유. 당일에 다른 ID로 다시 생성하지 않습니다. |
| `quiz_generation_jobs` | UUID, `session_id UNIQUE`, 상태·실행 token·lease·다음 실행 시각, 선택·설정·알고리즘 snapshot. 세션이 있어도 job이 없으면 최초 등록할 수 있습니다. |
| `quiz_slots` | `(generation_job_id, slot_no)` UNIQUE, 고정 형식·역할·학습 단위·Recipe·난도·지식 입력, 품질 회차, 상태·탈락 사유. 최초 외부 실행 후 다른 대상으로 몰래 바꾸지 않습니다. |
| `quiz_items` | UUID, `slot_id UNIQUE`, 불변 version=1, 질문·형식·선택지·정답 또는 rubric·짧은 해설, 난도/Recipe/알고리즘 snapshot, 최초 영구 무효화의 DB 시각 `invalidated_at`/사유. 공개 후 본문과 최초 무효화 시각을 수정하지 않습니다. |
| `quiz_item_claims` | `(item_id, vault_id, claim_id)` UNIQUE, 생성 입력의 import ID·내용 hash·검증/근거 snapshot. 필요한 모든 Claim과 과거 근거를 추적합니다. |
| `responses` | UUID, `item_id UNIQUE`, `submission_key UNIQUE`, 불변 정규화 payload·확신도·문항 version, `receipt_seq UNIQUE`, `accepted_at`, 제출 당시 지식/난도/학습 설정 snapshot. 원본 UPDATE/DELETE 금지입니다. |
| `grading_jobs` | UUID, `response_id UNIQUE`, 상태·요청 snapshot·실행 token·lease·다음 시각. MCQ는 외부 채점 job을 만들지 않습니다. |
| `grading_outcomes` | UUID, `response_id UNIQUE`, 채점 상태·정수 점수/최대 점수 또는 NULL, 사유·feedback·채점 version·결과 snapshot. 확정 결과를 새 설정으로 덮어쓰지 않습니다. |
| `generation_requests` / `generation_request_slots` / `generation_attempts` | 생성 논리 요청 ID·입력 hash·슬롯별 품질 회차와 `UNIQUE(request_id, attempt_no)`를 보존합니다. 실행기 점유 횟수와 통신 시도 수는 별개입니다. |
| `grading_attempts` | 고정 채점 job/request ID·입력 hash·실행 token/epoch·시도 번호·STARTED/RESPONDED/FAILED·결과/오류·backoff를 보존합니다. `UNIQUE(job_id, attempt_no)`와 1~3회 상한, 불변 identity/완료 결과를 DB에서도 제한합니다. |
| `learning_events` | UUID, `source_version`, response ID·원래 `receipt_seq`, `GRADED` 또는 `EXCLUDED`, 점수/난도/Recipe/가중치/설정 입력, 무효화 근거. 같은 원인 재처리를 UNIQUE로 막는 불변 이벤트입니다. |
| `learning_unit_states` / `recipe_states` | 단위/Recipe PK, 계산 결과와 대상 source version·알고리즘 version. 게시 여부는 전역 control로 구분하는 재생성 가능한 projection입니다. |
| `learning_replay_jobs` | 대기/실행/재시도·target source version·lease. 단일 사용자당 진행 작업을 합치되, 실행 중 새 이벤트가 들어오면 이전 target을 바꾸지 않고 후속 필요성을 남깁니다. |

DB CHECK는 형식·목표 allowlist, 음수 횟수 거부, confidence 정수 1~4, 채점 정수 범위, 정상 상태의 score 필수/미채점의 score NULL, lease 필드의 동시 존재/해제를 포함합니다. `max_score`는 MCQ=1, 주관식=3입니다. TRUE/FALSE를 정수로 강제 변환하지 않습니다. 이력 FK는 CASCADE 삭제를 사용하지 않습니다.

생성·채점·replay job은 복원 보류를 위해 `recovery_epoch`, `recovery_previous_status`를 보존하고, 생성 job은 `recovery_approved_at`도 가집니다. BLOCKED_BY_RECOVERY에는 실행 token·lease가 없어야 하며 이전 상태를 QUEUED로 일괄 덮어쓰지 않습니다. snapshot·기존 시도·다음 실행 시각은 그대로 유지합니다. 새로운 복원 epoch가 시작되면 이전 생성 재개 승인은 해제합니다. 이 필드들은 해당 작업 모델을 도입할 때 함께 구현합니다.

추가 학습 단위는 생성 POST가 실제 선정한 후보에 한해 등록하며, 아직 행이 없는 후보는 조회에서 초기 상태로 해석할 수 있습니다. GET이나 import만으로 학습 성공·승인·응답을 만들지 않습니다. 사용자 학습 승인이 필요한 `USER_APPROVED`는 6단계 승인 기능 전까지 계속 게이트에서 보류합니다.

### 3.2 snapshot과 숨길 정보

생성 입력에는 후보 선정 DB 시각, 목표/형식/역할, 학습 상태 version, Recipe version·보정값, 계산된 난도, 허용 Claim/근거, 프롬프트/도메인 스키마 version을 고정합니다. 작업 설정에는 provider/model/options 또는 명시적 대역 식별자, 통신 한도/시간 제한을 보존하고 비밀 키·Cookie·Authorization은 넣지 않습니다.

각 슬롯에 제공한 Claim을 보수적인 필수 의존성으로 저장합니다. LLM이 답변에서 일부만 사용했다고 선언했다는 이유로 나머지 의존성을 지우지 않습니다. 출력의 근거 ID는 제공한 집합 안에 있어야 하고, 서버가 제공하지 않은 ID·외부 지식을 정답 근거로 보충하지 않습니다.

브라우저의 질문 DTO는 질문·선택지 ID/본문·형식·목표·현재 사용 가능 여부만 반환합니다. 정답 ID·rubric·필수 답안·내부 프롬프트·실행 snapshot을 제외합니다. 제출 전에는 결과 API도 정답/해설을 반환하지 않습니다. 문항 조회와 결과 조회는 별도 응답 모델을 사용합니다.

### 3.3 학습 identity 저장의 구현 계약

4-C의 첫 변경은 [learning_models.py](../../backend/src/personal_learning_app/learning_models.py)의 `learning_units`·`generation_recipes`와 [learning_storage.py](../../backend/src/personal_learning_app/learning_storage.py)의 최소 등록·조회 함수입니다. 출제 후보가 결정됐을 때 같은 단위·유형을 계속 참조할 수 있게 ID를 보존하는 기반입니다. 숙련도·복습 일정·보정값·응답은 아직 저장하지 않습니다. 생성 작업 저장은 3.4에서 별도로 다룹니다.

후속 생성 서비스의 흐름은 **현재 지식/출제 게이트 확인 → 후보와 Recipe 선정 → 명시적 트랜잭션에서 identity 확보·세션/작업 등록 → commit**입니다. 이번 함수는 이 중 identity 확보만 구현합니다. 인증·현재 게이트·학습 상태의 최신성·날짜·복원 보류와 잠금 순서는 후속 서비스가 검사해야 합니다. 기존 import·GET·앱 기동에는 등록 함수를 연결하지 않으며, 행이 있다는 사실을 학습 승인·성공·출제 허가로 취급하지 않습니다.

| 항목 | 구현한 계약 |
|---|---|
| 학습 단위 | UUID와 `(vault_id, concept_id, objective)` UNIQUE입니다. `(vault_id, concept_id)`는 기존 `knowledge_concepts` identity를 참조하며 현재 scope/import를 FK에 넣지 않습니다. 유효한 목표 다섯 종류만 허용합니다. |
| Recipe | UUID와 `(prior_version, format, objective, reasoning_depth, context_complexity)` UNIQUE입니다. 같은 구성은 Vault/개념과 무관하게 같은 Recipe를 공유합니다. 현재 지원하는 `recipe-prior-v1`, MCQ/SUBJECTIVE, 목표 allowlist와 깊이/복잡도 1~4를 DB CHECK로 제한합니다. 새로운 prior는 계산 계약과 migration을 함께 확장해야 합니다. |
| 생성 시각 | DB가 `created_at TIMESTAMPTZ`를 부여합니다. 반복 등록으로 ID·원래 생성 시각을 갱신하지 않습니다. |
| 등록 | `ensure_learning_unit(session, LearningUnitKey)`와 `ensure_generation_recipe(session, RecipeKey)`가 기존 불변 입력을 재사용합니다. 호출자의 명시적 `Session.begin()` 안에서 자연키 UNIQUE 충돌만 `INSERT ... ON CONFLICT DO NOTHING`으로 수렴시키고 기존 행을 조회합니다. 다른 PK/FK/CHECK 오류는 숨기지 않습니다. |
| 조회 | `get_learning_unit`·`get_generation_recipe`는 해당 키의 ORM 행 또는 None을 반환합니다. 미등록 단위·Recipe를 자동 생성하지 않고, 호출자 Session의 대기 중 변경도 autoflush하지 않습니다. |
| 트랜잭션 | 내부 commit·rollback·별도 Session은 없습니다. 등록도 autoflush하지 않으며 참조할 지식 identity는 먼저 DB에 반영돼 있어야 합니다. 상위 작업이 실패하면 identity 생성도 같은 트랜잭션에서 rollback합니다. 기존 인증·import와 동일한 명시적 트랜잭션 검사를 `db.require_transaction`으로 공유합니다. |
| 동시 등록 | 기본 READ COMMITTED에서 같은 키의 경쟁은 같은 행으로 수렴합니다. 첫 삽입이 rollback하면 대기하던 삽입이 새 행을 생성할 수 있습니다. 더 높은 격리 수준의 직렬화/가시성 오류는 호출자가 전체 트랜잭션을 다시 실행해야 하며 함수가 자동 재시도하지 않습니다. |
| 이력 보존 | 등록 함수는 기존 identity를 UPDATE/DELETE하지 않습니다. 개념 제목 변경·FULL 재게시·비활성화·scope 이동에도 기존 ID를 유지합니다. 관련 개념의 물리 삭제는 FK가 막으며 CASCADE 삭제를 사용하지 않습니다. ORM 행을 받은 내부 호출자도 identity 필드를 수정하지 않습니다. |

`0006_learning_identities` migration은 빈 테이블만 추가하고 학습 identity나 학습 상태를 seed하지 않습니다. 전체 ORM metadata는 기존 Base를 공유하는 `learning_models.Base`를 통해 등록하며 migration·전체 스키마/보존 검증에서 같은 테이블 집합을 사용합니다. 기존 DB의 새 코드 배포는 [운영 절차](../operations.md)에 따라 백업 뒤 명시적으로 migration합니다. 전체 백업/격리 복원 검증에는 가짜 단위·Recipe를 넣어 컨테이너 재생성·복원 시 앱 소유 ID가 유지되는지 확인합니다. import 변경 뒤 identity 보존은 별도 통합 사례로 확인합니다.

### 3.4 날짜별 세션·생성 작업 저장의 구현 계약

4-C-2는 후속 출제 서비스가 **선정 입력을 고정해 세션/작업을 원자적으로 등록하고, 재요청에서는 같은 작업을 조회**할 수 있게 합니다. [quiz.py](../../backend/src/personal_learning_app/quiz.py)의 `GenerationPlan`, [quiz_storage.py](../../backend/src/personal_learning_app/quiz_storage.py)의 최소 내부 함수와 `0007_quiz_generation` migration을 추가했습니다. 이 저장 함수 자체는 출제 허가나 실행기가 아닙니다. 현재 HTTP 경로·lifespan·import에서는 호출하지 않습니다.

| 저장 대상 | 현재 구현한 제약 |
|---|---|
| `learning_control` | `id=1` 단일 행, nullable UUID `recovery_epoch`, `recovery_required`, `projection_rebuild_required`를 저장합니다. 복구 보류이면 epoch와 재계산 필요 표시가 필수입니다. 등록과 복원 준비는 이 행을 먼저 잠가 직렬화합니다. 접수 순번·source version은 사용하는 후속 기능에서 추가합니다. |
| `daily_sessions` | 날짜 UNIQUE, 다음 서울 자정과 정확히 일치하는 `deadline_at`, 음수 계획 수 거부, 두 상태 allowlist, 공개/종료 필드 조합을 CHECK로 제한합니다. 생성 등록은 `PLANNED/QUEUED`만 만들고 공개·종료를 수행하지 않습니다. |
| `quiz_generation_jobs` | 세션 FK와 세션당 작업 UNIQUE, 상태 allowlist, RUNNING일 때만 token/lease 동시 필수, 복구 보류의 epoch/이전 상태 필수, 승인 시 epoch 필수, JSON 객체와 숫자 schema version 1을 CHECK로 제한합니다. CASCADE 삭제는 없습니다. |

`GenerationPlan`은 strict·불변 입력입니다. 현재는 `schema_version=1`, 명시적 `execution_backend=SCRIPTED`, UTC로 정규화한 선정 시각, 프롬프트 version, 전체 학습 파라미터와 슬롯 입력을 저장합니다. 슬롯별 단위/Recipe 자연키·계산 난도·import ID·Claim/검증/근거 전체 snapshot을 보존합니다. 슬롯 번호와 단위 중복, prior version 불일치, 알 수 없는 필드/버전/대역을 거부하며 UTF-8 JSON 최대 1 MiB로 제한합니다. LLM 요청의 회당 최대 4슬롯 제한을 하루 계획의 문항 수 상한으로 사용하지 않습니다. 운영 제공자·가격/통신 설정, 선정 역할·학습 상태 version 등 선정 감사 정보는 실제 선정/실행 서비스와 함께 확장해야 합니다. 현재 snapshot을 운영용 출제 입력의 완성으로 취급하지 않습니다.

내부 호출 계약은 다음과 같습니다.

- `get_daily_generation(session, day)`와 `get_today_generation(session)`은 세션/작업을 한 SELECT로 읽으며 없으면 둘 다 `None`입니다. 후자는 DB 시각의 서울 날짜를 사용합니다. 조회는 autoflush·초기화·작업 등록·복구 해제를 하지 않습니다. 기존 ORM 행은 최신 DB 값으로 갱신하되, 같은 Session의 전역 복구/세션/생성 작업에 미저장 변경이 있으면 `PENDING_QUIZ_CHANGES`로 거부해 변경 유실을 막습니다. 등록·복원 준비의 잠금 조회에도 같은 검사를 적용하며 호출자가 명시적으로 `flush()`한 뒤 진행해야 합니다. 아직 추가만 한 새 행이나 다른 모델의 변경을 자동 flush하지 않습니다. 반환하는 ORM 행에는 비공개 snapshot이 있으므로 향후 브라우저 DTO로 직접 직렬화하지 않습니다.
- `register_today_generation(session, plan)`은 호출자의 명시적 루트 `Session.begin()`이 필요하며 내부 commit을 하지 않습니다. 전역 행을 잠근 뒤 DB 시각으로 날짜를 계산하고 복구 보류/재계산 필요 상태를 거부합니다. 날짜를 클라이언트에서 받지 않습니다.
- 당일 작업이 이미 있으면 입력·ID·상태·다음 실행 시각을 그대로 반환합니다. 다른 계획이나 `plan=None`으로도 작업을 교체하거나 재시도 시각을 앞당기지 않습니다. 세션만 있는 경우에는 미공개 `PLANNED/PENDING`에만 최초 작업을 붙입니다. 종료·공개 세션을 다시 열지 않습니다.
- 새 작업에는 명시적 계획이 필요하며 선정 시각은 미래가 아니고 DB 기준 당일이어야 합니다. 세션/작업 생성과 계획 수 갱신은 같은 트랜잭션입니다. 마지막 DB 날짜 재검사에서 자정을 넘으면 `DATE_CHANGED`로 실패합니다. 이 오류를 포함한 **모든 실패는 호출자가 전체 rollback**해야 합니다. 날짜 정리·실제 점유/재시도·종료·공개 함수는 후속 구현입니다.
- 이 계층은 내부 입력의 구조와 저장 정합성만 담당합니다. 후속 API/서비스는 인증·Origin/CSRF와 전역→세션 잠금 순서를 지키며, 앞선 Vault/scope 잠금 아래 현재 지식 게이트·설정·선정 상태를 재검사해야 합니다. commit 직전 인증/날짜 검사도 호출자가 연결합니다. 현재 코드로 미검증 입력의 실행을 허가하지 않습니다.

migration은 세션/작업을 seed하지 않고 기술용 전역 행 하나만 `false/false/NULL epoch`로 만듭니다. 개인 지식·학습 이력·LLM 설정은 넣지 않습니다. 기존 인증·지식·단위/Recipe 데이터는 보존하며 앱 기동 시 migration을 자동 실행하지 않습니다. 복원 준비는 9.3의 계약 중 **전역 보류·미완료 생성 작업 보류·token/lease 무효화**까지 연결했습니다. 새 FULL이나 재시작은 이를 해제하지 않으며 재개 명령은 아직 없습니다.

### 3.5 슬롯·비공개 문항·전체 Claim 저장의 구현 계약

4-C-3은 고정된 생성 계획을 슬롯 행으로 옮기고, 실행 결과의 구조 검증을 통과한 문항과 원래 제공한 모든 Claim을 같은 트랜잭션에 저장합니다. [quiz_item_storage.py](../../backend/src/personal_learning_app/quiz_item_storage.py)의 내부 함수와 `0008_quiz_items` migration을 추가했습니다. **이 저장 성공은 문항 공개나 현재 출제 허가가 아닙니다.** HTTP·앱 기동·지식 import는 이 등록 함수를 호출하지 않으며 질문·정답/rubric·근거를 브라우저에 제공하지 않습니다.

| 저장 대상 | 구현한 내용과 제약 |
|---|---|
| `quiz_slots` | UUID, 작업 FK, 양의 슬롯 번호, 단위/Recipe FK, 고정 `GenerationSlot` JSON, 상태와 생성 시각입니다. `(generation_job_id, slot_no)`와 `(generation_job_id, unit_id)`가 각각 UNIQUE이며 상태 allowlist와 JSON의 슬롯 번호 일치를 CHECK로 제한합니다. |
| `quiz_items` | UUID, 슬롯 FK/UNIQUE, 고정 version=1, 형식·질문/선택지·정답 또는 rubric·해설 JSON, 계획 당시 난도와 전체 학습 파라미터 snapshot, 생성 시각을 저장합니다. 형식·난도 범위·JSON 형식/알고리즘·무효화 시각/사유의 동시 존재를 CHECK로 제한합니다. 최초 무효화 필드는 기본 NULL이며 실제 무효화 함수는 후속 연결입니다. |
| `quiz_item_claims` | `(item_id, vault_id, claim_id)` PK, 원래 import ID·내용 hash·검증 revision과 Claim 전체 JSON입니다. 지식 불변 버전의 `(import_id, vault_id, claim_id)`를 복합 FK로 참조하며 hash·revision·JSON identity를 CHECK로 제한합니다. LLM이 인용하지 않은 입력 Claim도 포함합니다. |

모든 FK는 CASCADE 삭제를 사용하지 않습니다. migration은 빈 테이블만 추가하고 기존 데이터·개인 학습 이력·LLM 설정을 seed하거나 변경하지 않습니다. 데이터의 전체 구조·출처 일치는 내부 저장 함수가 추가 검증하며 DB CHECK가 전체 도메인 검증을 대신하지 않습니다.

쓰기 순서는 **명시적 루트 트랜잭션 → learning_control → 세션 → 생성 작업 → 슬롯/문항**입니다. 인증과 필요한 Vault/scope의 선행 잠금은 후속 서비스 책임입니다. 기존 미저장 변경 보호 검사를 세 새 모델에도 적용하여 강제 재조회로 호출자 변경을 잃지 않게 합니다. 함수는 autoflush·내부 commit을 하지 않으며, **모든 오류는 호출자가 전체 rollback**해야 합니다.

- `ensure_generation_slots(session, job_id)`는 작업에 저장된 `GenerationPlan`을 다시 검증하고 같은 서울 날짜·미공개 PLANNED 세션과 QUEUED/RUNNING/RETRY_WAIT 작업만 처리합니다. 복구 보류·재계산 필요 상태를 거부합니다. 각 Claim의 전체 snapshot과 hash/검증 revision을 실제 불변 지식 버전과 대조하고, 같은 버전의 상충하는 snapshot도 거부합니다. 현재 게이트가 아닌 **과거 입력 출처의 일치** 검사입니다.
- 슬롯은 고정 계획에서만 만들고 기존 단위/Recipe의 멱등 등록 함수를 재사용합니다. 반복 호출은 ID·생성 시각·진행 상태를 유지하며 계획과 다른 번호·단위·Recipe·입력은 `SLOT_PLAN_MISMATCH`로 거부합니다. 슬롯 생성은 원래 계획의 구체화이며 후보를 다시 선정하지 않습니다. 품질 회차·제외 사유와 선정 역할/학습 상태 version은 실제 실행/선정 서비스에서 함께 확장합니다.
- `store_generated_item(session, job_id, slot_no, value, execution_token=..., recovery_epoch=...)`는 미리 등록한 슬롯에만 문항을 저장합니다. DB의 RUNNING 작업·현재 token·유효 lease·작업/전역 epoch 일치를 검사하고 날짜와 lease를 저장 끝에 다시 확인합니다. 보통 epoch가 없는 실행은 양쪽 모두 NULL일 때만 일치합니다. 오래된 실행은 `EXECUTION_REPLACED`로 거부하며 이 함수가 점유·lease 갱신·외부 호출을 수행하지 않습니다.
- 문항 구조 검증은 기존 LLM 출력 검증에서 분리한 `validate_slot_item`을 공유합니다. 슬롯 번호·형식·허용 Claim 참조·보기/단일 정답 또는 rubric 배점/크기·자체점검을 검증하며 입력 모델 객체도 필드를 다시 검증합니다. 통과한 문항·고정 난도/파라미터·전체 Claim은 함께 삽입하고 슬롯을 VALIDATED로 바꿉니다. 일부 저장 뒤 날짜·lease가 바뀌거나 DB 오류가 나면 모두 rollback해야 합니다.
- 같은 슬롯에 동일 결과를 다시 저장하면 기존 문항을 반환합니다. 다른 본문/파라미터/난도는 `ITEM_CONFLICT`이며 ID·최초 시각·근거·무효화 이력을 덮어쓰지 않습니다. EXCLUDED 슬롯에는 새 문항을 넣지 않습니다. 기존 문항이 있어도 쓰기 호출에는 현재 실행 검사가 필요하며 종료/복원 후 확인은 읽기 함수를 사용합니다.
- `get_generation_slots(session, job_id)`와 `get_quiz_item(session, item_id)`는 읽기 전용입니다. 문항과 전체 Claim은 한 SELECT로 함께 읽습니다. 없는 작업의 슬롯은 빈 tuple, 없는 문항은 None이며 원본 JSON·정답/rubric을 포함하는 내부 ORM 결과를 반환합니다. 복원 보류 중에도 조회할 수 있고 새 행·공개·작업 실행·현재 학습 승인을 만들지 않습니다.

질문 fingerprint의 중복/최근 공개 제한, 현재 Claim 게이트, 선정 감사 정보, 실제 요청/시도·품질 회차와 부분 공개/실패 판정은 생성 서비스의 후속 범위입니다. 4-D에서 공개를 열기 전에 이 검사를 연결해야 합니다. 문항 본문·전체 근거 snapshot은 import 뒤에도 보존합니다. 영구 무효화 시각/사유와 응답 학습 효과 제외/replay의 연결은 3.21에서 구현했습니다. 복원 준비는 기존대로 작업만 보류하고 슬롯·문항·Claim을 그대로 보존하며 재개 명령은 아직 없습니다.

### 3.6 답변 원본·접수 순번 저장의 구현 계약

4-C-4는 공개된 문항에 대한 답변 원본과 당시 학습 입력을 보존하는 **내부 저장 단계**입니다. `0009_quiz_responses`가 빈 `responses` 테이블과 `learning_control.next_receipt_seq`를 추가합니다. 원본 저장 함수 자체는 채점·학습 효과·HTTP/UI를 연결하지 않습니다. 주관식 답변/job의 원자적 등록은 3.7의 통합 함수를 추가했으며, MCQ 답변/결과와 학습 이벤트는 3.8~3.9에서 확장하며 공개 제출 서비스는 후속 연결입니다.

- `responses`는 UUID, 문항 FK/UNIQUE, 제출 키 UNIQUE, 문항 version, 확신도, 접수 순번 UNIQUE, DB 접수 시각, 정규화 답변과 원래 입력 JSON을 저장합니다. 원본을 변경·삭제하는 함수는 제공하지 않습니다. FK는 CASCADE 삭제를 사용하지 않습니다.
- 내부 `AnswerSubmission`은 제출 키 UUID·문항 version=1·확신도 정수 1~4와 형식별 답변을 검증합니다. bool/문자열 숫자·불필요한 필드를 거부합니다. 내부 답변에는 MCQ/SUBJECTIVE discriminator가 있으며 HTTP 서비스는 저장 문항 형식으로 이를 구성해야 합니다. MCQ는 실제 보기 ID여야 하고 주관식은 앞뒤 공백을 제거한 비어 있지 않은 최대 4,000자·UTF-8 16 KiB입니다. NUL·잘못된 UTF-8을 거부합니다. 원본 모델 객체도 다시 검증해 우회 생성된 필드를 수락하지 않습니다.
- `store_response(session, item_id, value)`는 명시적 루트 `Session.begin()` 아래 지식 Vault/scope→전역 control 행→세션→문항 순으로 잠급니다. 같은 제출 키와 정규화 item/version/answer/confidence는 기존 ID·순번·시각·snapshot을 그대로 반환합니다. 이 반환은 날짜 변경·문항 무효화·복원 보류 중에도 가능합니다. 같은 키의 다른 내용은 `SUBMISSION_CONFLICT`, 이미 답한 문항에 다른 키는 `ALREADY_ANSWERED`입니다. 오류에는 기존 답변 본문을 담지 않습니다.
- 신규 저장에는 복원 보류가 없어야 하고, DB 기준 당일의 공개 READY/IN_PROGRESS 세션과 영구 무효화되지 않은 VALIDATED 문항이어야 합니다. 재계산 대기만으로 이미 공개된 문항의 제출을 차단하지 않습니다. 문항/슬롯/전체 Claim snapshot의 구조·출처 일치를 확인하고 질문·정답/rubric·난도·Recipe/단위·당시 전체 학습 파라미터·기여 가중치 1과 인용하지 않은 입력 Claim까지 보존합니다. 현재 설정으로 과거 입력을 교체하지 않습니다.
- 접수 순번은 전역 행을 잠근 상태에서 현재 값을 배정하고 답변 삽입과 같은 트랜잭션으로 증가시킵니다. 예를 들어 첫 제출은 1을 받고 다음 값은 2가 됩니다. 중복 재전송이나 실패한 저장은 증가시키지 않습니다. BIGSERIAL 할당 순서를 commit 순서로 간주하지 않습니다. 정수 상한에 도달하면 `RECEIPT_EXHAUSTED`로 거부합니다.
- 새 답변 저장 전후에 현재 지식 게이트와 고정 내용 hash/문맥을 검사하고, 쓰기 끝에 DB 날짜·공개/무효화 조건도 다시 검사합니다. 함수는 autoflush·내부 commit·완료 상태 전이·채점을 하지 않습니다. 모든 오류는 호출자가 전체 rollback해야 합니다. `get_response(session, item_id=...)`는 없으면 None을 반환하는 읽기 전용 조회이며 응답을 포함한 미저장 퀴즈 변경은 기존 보호 검사로 거부합니다. 반환 ORM에는 비공개 문항 입력이 있으므로 브라우저 DTO로 직접 직렬화하지 않습니다.

현재 지식 게이트와 선행 지식 잠금은 저장 단계에 연결했습니다. **인증/Origin/CSRF와 commit 직전 인증·날짜 재검사는 공개 제출 서비스의 책임입니다.** 호출자가 control을 먼저 잠근 뒤 이 함수를 부르는 방식으로 잠금 순서를 뒤집지 않습니다. 새 API나 앱 기동/import가 이 저장 함수를 호출하지 않습니다. 백업·격리 복원과 복원 준비는 이미 수락된 원본/순번을 그대로 보존합니다. 채점 job 등록과 복원 보류는 3.7에서 확장했으며 작업 재개는 후속 구현입니다.

### 3.7 주관식 답변·채점 작업 등록과 복원 보류의 구현 계약

4-C-5는 주관식 원본 답변과 그 답변을 채점할 작업의 영속화를 하나의 트랜잭션으로 묶습니다. `0010_grading_jobs`가 빈 `grading_jobs` 테이블을 추가하며 기존 답변에 작업을 자동 seed하지 않습니다. 기존 답변 저장 함수와 `SubjectiveGradingRequest`를 재사용합니다. **채점 결과/학습 이벤트 저장은 3.8~3.9에서 확장하며 실제 실행기·외부 호출·비용/시도 기록·HTTP 제출은 후속 범위**입니다.

- `grading_jobs`는 UUID, 응답 FK/UNIQUE, 상태, 불변 요청 snapshot, 실행 token/lease, 다음 실행 시각, 복구 epoch/이전 상태와 생성 시각을 저장합니다. 상태는 QUEUED/RUNNING/RETRY_WAIT/BLOCKED_BY_RECOVERY/SUCCEEDED/FAILED/CANCELLED입니다. RUNNING에만 token과 lease가 함께 있어야 하고, 복원 보류에는 epoch와 QUEUED/RUNNING/RETRY_WAIT 중 이전 상태가 필요합니다. 예산 부족은 후속 결과의 SKIPPED_BUDGET로 마감하며 이 작업에 BLOCKED_BY_BUDGET 상태를 추가하지 않습니다. FK는 CASCADE 삭제를 사용하지 않습니다.
- `GradingPlan`은 `schema_version=1`, 명시적인 `execution_backend=SCRIPTED`와 기존 `SubjectiveGradingRequest`를 포함하는 strict·불변 JSON 계약입니다. envelope와 요청 모두 UTF-8 1 MiB 상한을 적용합니다. 서버가 최초 등록 시 논리 request UUID를 한 번 부여하고, 응답 ID·문항 ID·프롬프트 version·원래 질문/rubric·학습 단위·인용하지 않은 입력까지 포함한 전체 Claim·정규화 답변을 고정합니다. 현재 문항이나 최신 Wiki·설정으로 입력을 다시 만들지 않습니다. 운영 제공자/가격/통신 설정과 실제 호출 이력은 후속 서비스에서 확장하며 대역을 운영 fallback으로 사용하지 않습니다.
- `store_subjective_response(session, item_id, value, execution_backend=..., prompt_version=...)`는 명시적 루트 `Session.begin()`이 필요합니다. 주관식 형식을 확인한 뒤 지식 Vault/scope→전역 control 행 순으로 잠그고 기존 답변 저장의 당일·공개·현재 지식 게이트·문항 유효성·멱등 검사를 적용합니다. 새 답변의 원본·접수 순번과 QUEUED 작업·고정 입력을 같은 트랜잭션에 저장하고, 작업 삽입 뒤 날짜가 바뀌면 전체 rollback합니다. 내부 commit·외부 호출·실행 점유·점수 부여는 하지 않습니다. 모든 오류는 호출자가 전체 rollback해야 합니다.
- 같은 제출 키의 정규화 답변과 작업이 이미 있으면 기존 응답/job ID·논리 request ID·snapshot·상태·다음 실행 시각·복구 epoch를 그대로 반환합니다. 이때 현재 프롬프트/대역 설정을 적용하지 않으며 설정이 없거나 날짜 변경·문항 무효화·복원 보류 중이어도 기존 수락을 확인할 수 있습니다. 다른 내용/다른 키는 기존 답변 저장의 충돌 규칙을 따릅니다. MCQ에는 이 함수로 작업을 만들지 않습니다.
- 답변은 이미 존재하지만 작업이 없으면 `GRADING_JOB_MISSING`으로 거부합니다. 원본만 있는 상태는 정상적인 원자적 등록 결과가 아니며, 과거 최종 미채점을 새 작업으로 되살리는 자동 보완을 하지 않습니다. 점검·명시적 복구 정책은 해당 기능 도입 시 확정합니다. 읽기 함수는 작업이 없는 상태를 그대로 보여 줍니다.
- `get_grading_job(session, response_id)`는 응답당 작업을 한 SELECT로 읽고 없으면 None을 반환합니다. autoflush·작업 등록·재시도·복구 해제를 하지 않습니다. 기존 미저장 퀴즈 변경 보호에 GradingJob도 포함해 같은 Session의 변경을 강제 재조회로 잃지 않게 합니다. ORM 결과에는 비공개 원본 요청이 있으므로 브라우저 DTO로 직렬화하지 않습니다.

`prepare-restore`는 기존 전역 복원 보류와 생성 작업 처리에 이어 같은 트랜잭션에서 미완료 채점 작업을 BLOCKED_BY_RECOVERY로 전환합니다. 최초 이전 상태와 요청·ID·논리 request ID·backoff는 보존하고 token/lease는 지우며 전역 epoch를 적용합니다. 반복 실행은 같은 epoch/이전 상태를 유지하고 새로 보류한 수만 반환합니다. SUCCEEDED/FAILED/CANCELLED 작업과 원본 답변은 보존합니다. 내부 `prepare_grading_restore`는 같은 루트 트랜잭션에서 전역 보류를 먼저 설정한 호출자만 사용합니다. CLI 결과에 `blocked_grading_jobs`와 채점 작업 보류 수를 추가했습니다. 새 FULL·앱 기동은 채점 작업을 재개하지 않습니다.

이 함수는 지식 선행 잠금과 현재 게이트를 연결한 답변 저장을 재사용합니다. **인증/Origin/CSRF와 commit 직전 인증·날짜 검사는 공개 제출 서비스에서 결합해야 합니다.** 실제 채점은 그 commit 뒤에만 시작합니다. 이후 날짜가 지났다는 이유만으로 이미 수락된 작업을 만료시키지 않으며, 실행/결과 반영의 영구 무효화·token/lease/epoch 검사와 최종 미채점은 실행기·결과 저장 단계에서 연결합니다.

### 3.8 불변 채점 결과 저장의 구현 계약

4-C-6은 원래 답변에 대한 판정 결과를 보존하고 같은 실행의 재전송·늦은 결과를 구분하는 내부 저장 단계입니다. `0011_grading_outcomes`는 빈 결과 테이블만 추가하며 기존 답변을 자동 채점하지 않습니다. [quiz_outcome_storage.py](../../backend/src/personal_learning_app/quiz_outcome_storage.py)의 함수는 명시적 루트 `Session.begin()`을 요구합니다. **학습 이벤트는 3.9에서 확장하며 replay·세션 완료 전이·실행기·유료 호출·공개 제출 API/UI는 아직 연결하지 않습니다.**

- `grading_outcomes`는 UUID, 응답 FK/UNIQUE, 상태·점수/최대 점수·사유·feedback·채점 version·결과 JSON·생성 시각을 저장합니다. FK는 CASCADE 삭제를 사용하지 않습니다. `mcq-v1`은 최대 1점, `subjective-grading-v1`은 최대 3점입니다. GRADED만 범위 안의 정수 점수와 NULL 사유를 가지며 UNCERTAIN/FAILED/SKIPPED_BUDGET/INVALIDATED는 점수 NULL과 사유를 요구합니다. 미채점과 실제 0점을 구분합니다.
- `store_mcq_response(session, item_id, value)`는 기존 원본 저장의 공개·당일·문항 유효성·제출 키 검사를 재사용합니다. 답변·접수 순번과 **수락 당시 snapshot의 정답/해설**에 따른 0/1점 결과를 같은 트랜잭션에 저장합니다. confidence는 정답 판정에 영향을 주지 않습니다. MCQ에는 채점 job·외부 호출을 만들지 않습니다. 결과 삽입 후 날짜가 바뀌면 원본/순번까지 rollback합니다.
- 같은 MCQ 제출의 재전송은 기존 답변과 결과를 반환하고 현재 설정·문항 무효화·복원 보류로 과거 결과를 재작성하지 않습니다. 기존 원본에 결과가 없으면 `GRADING_RESULT_MISSING`으로 거부합니다. 원본만 저장된 과거 행을 자동 보완하거나 재채점하지 않습니다.
- `store_subjective_outcome(session, response_id, result, execution_token=..., recovery_epoch=...)`는 원래 `GradingPlan`과 답변의 질문/rubric·전체 Claim·단위·정규화 답변이 일치하는지 확인합니다. 기존 LLM 계약의 결과 검증을 재사용해 원본 rubric 항목/배점/합계와 점수·불확실 사유를 다시 검사하며, 이미 생성된 모델 객체도 검증을 우회하지 못합니다. 결과 JSON에 평가 항목·feedback·오류 주장·보고된 토큰 사용량과 job/request ID·수락한 token/epoch를 보존합니다. 토큰 사용량은 비용 예약/시도 원장의 대체물이 아닙니다.
- 최초 주관식 결과는 전역 복구 행→세션→채점 job→문항/답변을 잠그고, 전역 복원 보류 없음·문항 미무효화·RUNNING·현재 token·유효 lease·일치 epoch를 요구합니다. 결과 삽입 뒤 같은 경계를 다시 확인하고 작업 종료 UPDATE 뒤에도 lease 만료를 검사합니다. GRADED/UNCERTAIN 결과와 job SUCCEEDED를 원자적으로 저장하고 token/lease를 비웁니다. 점수 확정 전 날짜가 지났다는 이유로 이미 수락된 답변을 만료시키지 않습니다.
- 이미 저장한 결과는 수락 당시 token/epoch와 전체 정규화 내용이 같은 재전송에만 그대로 반환합니다. 이 읽기 확인은 작업 종료·lease 만료·후속 무효화·복원 준비 후에도 가능하지만 새 실행을 승인하지 않습니다. 다른 실행은 `EXECUTION_REPLACED`, 같은 실행의 상충 결과는 `GRADING_RESULT_CONFLICT`로 거부합니다. 결과를 바꾸거나 학습 효과를 중복 생성하지 않습니다.
- `store_ungraded_outcome(..., reason, execution_token=..., recovery_epoch=...)`는 같은 실행 경계에서 최종 미채점을 저장합니다. BUDGET_UNAVAILABLE은 SKIPPED_BUDGET/job CANCELLED, ATTEMPTS_EXHAUSTED/INVALID_OUTPUT/PERMANENT_ERROR/NOT_CONFIGURED는 FAILED/job FAILED이며 모두 점수 NULL입니다. 이 함수는 재시도 가능한 중간 실패를 판정하지 않으므로 후속 실행기가 시도/비용 정책에 따라 최종성부터 결정해야 합니다. 자동 재채점·작업 부활은 하지 않습니다.
- `record_invalidated_outcome(session, response_id)`는 같은 트랜잭션에서 이미 영구 무효화한 문항만 처리합니다. 기존 결과는 점수/feedback/상태를 그대로 보존합니다. 결과가 없으면 INVALIDATED·점수 NULL로 기록하고 미완료 채점 job을 취소하며 token/lease를 해제합니다. 최종 job만 있고 결과가 없는 불일치는 자동 보완하지 않습니다. EXCLUDED 학습 이벤트는 3.9에서 연결하며 import 호출·현재 합계에서의 제외/계산 게시는 후속 단계입니다.
- `get_grading_outcome(session, response_id)`는 한 SELECT만 수행하고 없으면 None입니다. autoflush·외부 호출·새 job/결과를 만들지 않으며, 미저장 결과 변경은 기존 퀴즈 보호 검사로 거부합니다. 결과 객체에는 정답과 비공개 채점 입력이 있으므로 브라우저 DTO로 직접 직렬화하지 않습니다.

함수는 내부 commit을 하지 않으며 호출자는 모든 오류에서 루트 트랜잭션을 rollback해야 합니다. 결과의 불변성은 내부 저장 함수의 계약으로 보장하며 결과 수정/삭제 경로를 제공하지 않습니다. 백업·격리 복원·복원 준비·새 FULL에서도 확정 결과는 보존합니다. 공개 제출을 열기 전에는 현재 지식 게이트와 인증/Origin/CSRF, import 무효화와 학습 이벤트 등록을 같은 업무 트랜잭션에 연결해야 하며 이 저장 성공만으로 학습 계산 반영을 완료했다고 간주하지 않습니다.

### 3.9 학습 이벤트와 원본 version 저장의 구현 계약

4-C-7은 **채점 결과 → 당시 학습 입력 이벤트 → 재계산 필요 표시**까지를 같은 트랜잭션으로 보존합니다. 예를 들어 접수 순번 9의 주관식이 먼저 채점되면 이벤트의 `source_version=1`, 원래 `receipt_seq=9`가 됩니다. 이후 더 이른 답변의 결과가 들어와도 접수 순서를 바꾸지 않으며 후속 replay가 원래 순서로 계산합니다. 이벤트 저장 성공은 숙련도·복습 일정 게시 완료를 의미하지 않습니다.

`0012_learning_events`와 [learning_event_storage.py](../../backend/src/personal_learning_app/learning_event_storage.py)를 추가합니다. 새 테이블은 빈 상태이고 전역 `source_version`·`published_source_version`은 0에서 시작합니다. 기존 지식·인증·답변·결과·접수 순번·복구 상태를 보존하고, 과거 결과를 이벤트로 자동 backfill하거나 새로운 학습 성공으로 만들지 않습니다.

- `learning_events`는 UUID, 응답/결과 FK, 단위/Recipe FK, 원래 접수 순번, GRADED/EXCLUDED, 전역 source version, 불변 입력 JSON·생성 시각을 저장합니다. `(response_id, event_type)`와 source version은 각각 UNIQUE이며 이력 FK는 CASCADE 삭제를 사용하지 않습니다. DB CHECK는 양수 순번/version·지원 종류·JSON identity/유효성·점수/미채점·무효화 근거의 정합성을 검사합니다.
- 이벤트 입력은 기존 `LearningObservation`으로 검증합니다. 원래 응답의 질문 난도·학습 단위/Recipe·확신도·가중치·수락 시각·접수 순번·전체 파라미터와 확정 결과의 점수/최대 점수를 고정합니다. 현재 기본 설정으로 누락을 보충하지 않으며 단위/Recipe의 안정 ID가 원래 snapshot과 일치하는지도 확인합니다. 검증되지 않은 입력은 `LEARNING_INPUT_INVALID`로 거부합니다.
- 기존 MCQ 저장과 주관식 결과 저장이 새 GRADED 결과를 만들 때 이벤트를 같은 루트 트랜잭션에서 추가합니다. 실제 0점도 GRADED 입력입니다. 결과 저장·이벤트 삽입·version 갱신·작업 종료·commit 중 하나가 실패하면 원본/접수 순번까지 해당 트랜잭션의 모든 쓰기를 rollback합니다. MCQ는 이벤트 삽입 뒤에도 날짜를, 주관식은 실행 token/lease/epoch를 최종 검사합니다.
- 같은 결과 재전송에서는 기존 이벤트를 원래 입력과 대조하고 ID·source version을 유지합니다. 상충 이벤트는 `LEARNING_EVENT_CONFLICT`, 기존 GRADED 결과에 필요한 이벤트가 없는 불일치는 `LEARNING_EVENT_MISSING`입니다. 후자의 과거 결과를 새 효과로 자동 보완하지 않습니다. 읽기 전용 결과 조회는 원래 이력을 계속 제공합니다.
- UNCERTAIN/FAILED/SKIPPED_BUDGET에는 GRADED 이벤트를 만들지 않으며 점수를 0으로 대체하지 않습니다. 영구 무효화는 `record_invalidated_outcome`에서 별도 EXCLUDED 이벤트로 기록합니다. 이미 확정된 점수/feedback과 GRADED 이벤트는 그대로 보존하고, 채점 전 무효화의 제외 입력은 점수 NULL입니다. 과거 GRADED 이벤트가 없더라도 새로 결정한 영구 무효화 자체의 제외 이력은 기록할 수 있습니다.
- EXCLUDED는 원래 입력과 최초 무효화의 시각/사유를 보존하고 `valid=false`로 표시합니다. 재전송은 같은 이벤트를 반환하며 반복 무효화로 새 version을 만들거나 기존 문항을 부활시키지 않습니다. 복원 보류 중에도 로컬 무효화/제외 기록은 허용하고 전역 보류를 해제하지 않습니다. 실제 import 의존성 연결은 후속 단계입니다.
- 새 이벤트를 기록할 때만 `learning_control` 잠금 아래 source version을 1 증가시키고 `projection_rebuild_required=true`를 함께 저장합니다. `0 <= published_source_version <= source_version`을 유지하고 원본 version이 BIGINT 상한이면 `SOURCE_VERSION_EXHAUSTED`로 전체 거부합니다. 같은 이벤트 재전송은 상한에서도 조회할 수 있습니다. 원본/게시 version이 다르거나 재계산 플래그가 참이면 신규 생성 등록을 차단합니다. 현재 게시 version을 증가시키는 경로·재계산 완료를 표시하는 경로는 없습니다.
- 전역 행→세션→채점 job→문항/응답의 기존 잠금과 실행 소유권 검사를 재사용합니다. 내부 `_record_learning_event`의 신규 등록은 원래 응답/문항 잠금을 보유한 같은 루트 트랜잭션의 결과 저장 경로에서만 호출합니다. 기존 이벤트 확인은 전역 행 잠금 아래 읽기만 수행할 수 있습니다. 외부 호출·계산을 잠금 안에서 실행하지 않습니다. 결과 확정이 먼저 commit되면 복원 준비는 최종 결과/이벤트를 보존하고, 복원/무효화/token 교체가 먼저 commit되면 늦은 작업의 새 결과·이벤트를 거부합니다.
- `get_learning_events(session, response_id)`는 해당 응답의 이벤트를 source version 순으로 조회하며 없으면 빈 tuple입니다. autoflush·등록·계산·게시를 하지 않고 미저장 이벤트 변경을 기존 퀴즈 보호 검사로 거부합니다. 반환 객체는 내부 원본이며 공개 DTO가 아닙니다.

후속 replay는 응답별 GRADED와 EXCLUDED를 결합해 **응답당 하나의 현재 효력 입력**을 만들고 원래 접수 순서로 순수 계산에 전달해야 합니다. 전체 이벤트 행을 그대로 `replay_learning`에 넘기면 같은 응답이 중복되므로 허용하지 않습니다. replay 작업 등록/복원 보류는 3.10에서 확장하며, 실제 점유·계산 실행·projection 저장/게시·재개 명령·현재 import/API/UI 연결은 후속 PR입니다. 백업/격리 복원·복원 준비·새 FULL은 이벤트와 두 version을 보존합니다.

### 3.10 재계산 작업 등록과 복원 보류의 구현 계약

4-C-8은 **새 이벤트·source version → 영속 replay 필요 → 향후 계산/게시** 중 작업 등록과 복원 보류를 구현합니다. [learning_replay_storage.py](../../backend/src/personal_learning_app/learning_replay_storage.py)와 `0013_learning_replay`를 추가하며 migration은 기존 이벤트의 작업을 자동 seed하지 않습니다. 실제 점유·일관된 입력 snapshot·계산·projection 테이블/게시·작업 재개·HTTP/UI는 후속 PR입니다.

단일 사용자의 미완료 작업 하나가 전체 최신 학습 입력을 재계산할 필요를 대표합니다. **최신 요청은 이미 영속화한 `learning_control.source_version`이며 작업의 `target_source_version`은 실행 시 고정할 대상**입니다. 별도 최신 요청 열을 중복 저장하지 않습니다. 예를 들어 실행 target=1인 동안 새 이벤트가 source=2를 만들면 target·token·lease는 1의 실행 그대로 두고, source=2와 재계산 필요 표시가 후속 필요를 남깁니다. 이 실행의 오래된 결과를 게시하거나 후속 필요를 없애는 코드는 이번 단계에 없습니다.

- `learning_replay_jobs`는 UUID, 상태, nullable target source version, 실행 token/lease, 다음 실행 시각, 복구 epoch/이전 상태와 생성 시각을 저장합니다. 상태는 QUEUED/RUNNING/RETRY_WAIT/BLOCKED_BY_RECOVERY/SUCCEEDED/FAILED/CANCELLED이며 예산 상태를 넣지 않습니다. partial UNIQUE 인덱스는 앞의 네 미완료 상태 전체에서 최대 한 행만 허용합니다. 최종 이력은 삭제하거나 재사용하지 않습니다.
- DB CHECK는 지원 상태·0 이상의 target, RUNNING의 target/token/lease 필수와 다른 상태의 token/lease 해제, 복원 보류의 epoch/이전 상태, SUCCEEDED의 target 필수를 검사합니다. 실행 전 target은 NULL입니다. 미래 점유 서비스는 짧은 잠금 아래 최신 source version과 지식 head를 읽고 target을 고정해야 하며, 여러 READ COMMITTED 조회의 혼합을 허용하는 계약이 아닙니다.
- 새 이벤트 저장은 source version/재계산 필요 표시 갱신 뒤 같은 루트 트랜잭션에서 `_request_learning_replay`를 호출합니다. 미완료 작업이 없으면 QUEUED를 만들고 있으면 같은 작업을 반환합니다. source=published이고 재계산도 필요 없으면 작업을 만들지 않습니다. 같은 epoch/확정 target의 최종 작업을 새로운 원인 없이 자동 재등록하지 않습니다. 더 최신 이벤트는 별도 작업을 만들 수 있지만 기존 최종 행은 유지합니다.
- 새 이벤트의 대기 요청 병합은 최신 source version과 기존 미완료 작업의 조합으로 영속화합니다. 대기·실행·재시도·보류 작업의 target/token/lease/backoff/ID/생성 시각을 수정하지 않습니다. 작업은 이벤트 입력이 모두 저장된 commit 뒤에만 처리할 수 있습니다. 미래 게시/실행기는 source가 고정 target보다 앞서면 오래된 계산을 게시하지 않고 후속 필요를 남기거나 다음 작업으로 수렴해야 합니다.
- 등록·이벤트 재전송은 기존 작업 행을 갱신하지 않으며 전역 행 잠금 아래 판단합니다. 단순 조회는 전역 행을 잠그지 않습니다. 따라서 문항/응답을 잠근 이벤트 경로에서 기존 replay job의 쓰기 잠금을 뒤늦게 획득하지 않습니다. 새 작업 INSERT와 partial UNIQUE, 전역 행 잠금이 중복 등록을 막습니다. 3.20의 점유는 control → 세션(생성/채점) → job 순서를 지키며 job 잠금 뒤 앞 순서의 업무 잠금을 기다리지 않습니다.
- 미완료 작업의 epoch/보류 상태가 전역 복구 상태와 다르거나 target이 현재 source보다 앞서면 `REPLAY_STATE_CONFLICT`로 새 이벤트 전체를 rollback합니다. 같은 이벤트 재전송은 작업을 새로 만들지 않고 기존 미완료 작업 또는 해당 version 이상을 다룬 최종 target 이력의 존재만 확인합니다. 없으면 `REPLAY_JOB_MISSING`으로 거부하며 원래 결과/이벤트 조회는 보존합니다. 과거 누락을 새 작업으로 몰래 보완하지 않습니다.
- 전역 복원 보류 중 로컬 무효화로 새 이벤트가 생기면 기존 보류 작업을 유지하거나 현재 epoch의 BLOCKED_BY_RECOVERY·이전 상태 QUEUED·target NULL 작업만 만듭니다. QUEUED/RUNNING으로 우회하지 않으며 전역 보류·게시 version을 변경하지 않습니다. 활성 작업이 없는 이전 데이터의 복원 준비도 작업을 자동 seed하지 않습니다.
- `prepare-restore`는 기존 토큰/scope·생성/채점 처리에 이어 같은 트랜잭션에서 `prepare_replay_restore`를 호출합니다. 미완료 작업의 최초 이전 상태·target/backoff/ID/생성 시각을 보존하고 token/lease를 지우며 같은 전역 epoch를 적용합니다. 반복 실행은 같은 epoch/이전 상태를 유지하고 새로 보류한 수만 반환합니다. 최종 작업과 이벤트/source version은 그대로 둡니다. CLI 결과에는 `blocked_replay_jobs`와 재계산 작업 보류 수를 추가합니다.
- `get_learning_replay_job(session, job_id)`는 한 SELECT로 조회하고 없으면 None입니다. autoflush·등록·점유·실행·재개를 하지 않으며 기존 작업 객체의 미저장 변경은 퀴즈 보호 검사로 거부합니다. 쓰기 함수는 명시적 루트 `Session.begin()`을 요구하고 내부 commit을 하지 않으며, 호출자는 모든 오류에서 전체 rollback해야 합니다.

후속 계산/게시 PR은 이벤트를 응답당 하나의 효력 입력으로 결합하고, 고정 source version과 지식 head·token/lease/epoch를 대조해 모든 학습 상태를 원자적으로 게시해야 합니다. 현재 작업 등록·기동·폴링·새 FULL·복원 준비만으로 계산·외부 호출·작업 재개가 일어나지 않습니다. 백업/격리 복원은 작업 target·lease/backoff·복구 상태를 포함하며, 복원 준비 뒤에는 미완료 작업만 같은 epoch로 보류합니다.

### 3.11 학습 계산 결과 저장의 구현 계약

4-C-9는 **계산 결과 → 두 projection 테이블 저장 → 향후 최신 상태 게시** 중 저장 기반을 구현합니다. 목적은 순수 계산 결과를 보존하고 전체 교체·실패 rollback·복원 경계를 먼저 검증하는 것입니다. `0014_learning_projection`은 두 빈 테이블만 추가하며 기존 이벤트를 재계산하거나 원본/게시 version·복구 보류를 바꾸지 않습니다.

| 테이블 | 저장 값과 제약 |
|---|---|
| `learning_unit_states` | 기존 Learning Unit FK/PK, `source_version`, `algorithm_version`, theta·uncertainty, 유효/정답/부분/오답 수, 복습 간격·다음 복습/마지막 접수 시각, 최근 고확신 오답 수를 저장합니다. v1 숙련도 -3~3·uncertainty 0~1·양수 유효 응답 수와 세 결과 수의 합, 간격 1~30일, UTC 기준 시각 차이와 간격의 일치, 유한 시각, 최근 위험 수 0~min(5, 전체 오답 수)를 DB에서 검사합니다. |
| `recipe_states` | 기존 Recipe FK/PK, 대상 source/알고리즘 version, 보정값 -1~1·양수 유효 응답 수를 저장합니다. 두 테이블 모두 source version은 0 이상이며 현재 알고리즘은 `simple-learning-v1`입니다. 부동소수 NaN/Inf도 범위 제약으로 거부합니다. |

[learning_projection_storage.py](../../backend/src/personal_learning_app/learning_projection_storage.py)의 `replace_learning_projection`은 호출자가 시작한 루트 트랜잭션 안에서만 실행합니다. 기존 불변 `LearningProjection`과 단위/Recipe key를 재검증하고 bool/문자열 수치·NaN/Inf·중복 key·수량/시각 불일치를 `LEARNING_PROJECTION_INVALID`로 거부합니다. 계산 결과의 단위별/Recipe별 유효 응답 총수도 일치해야 합니다. source version 0은 빈 결과만 허용합니다. 과거 학습 원본·파라미터·접수 순서는 변경하지 않습니다.

짧은 `learning_control` 잠금 아래 대상 source version이 현재 원본 version과 같고 재계산 필요 표시가 참인지 확인합니다. 다르면 `LEARNING_STATE_CONFLICT`로 거부합니다. 모든 identity가 이미 존재하는지 확인하고 없으면 `LEARNING_IDENTITY_MISSING`을 반환하며 새 identity를 자동 등록하지 않습니다. 두 테이블 전체를 DELETE 후 삽입하고, 빈 결과는 기존 효과를 모두 제거합니다. caller가 오류를 받아 전체 트랜잭션을 rollback하며 두 테이블과 업무 상태의 일부만 commit하지 않습니다. 다른 연결은 commit 전의 중간 교체를 보지 않습니다.

저장 함수는 **`published_source_version`, `projection_rebuild_required`, 복구 보류와 replay 작업을 변경하지 않습니다.** 단위/Recipe 행의 version은 게시 완료를 뜻하지 않습니다. `get_learning_unit_state`·`get_recipe_state`는 저장된 값만 읽으며 초기화·자동 flush·계산·출제 허가를 수행하지 않습니다. 미flush 상태 변경을 원본과 섞지 않도록 기존 업무 상태 검사에 두 projection 모델을 포함하고 교체 시 pending insert/delete도 거부합니다.

이 함수는 3.13의 최종 게시 서비스가 사용하는 내부 저장 primitive이며 API·실행기에서 직접 호출하지 않습니다. 입력의 전체성·지식 head·현재 효력, replay token/lease·epoch 검사는 게시 서비스의 책임입니다. 해당 서비스는 지식 잠금부터 정해진 순서를 지키고 이 저장과 전체 게시 확정을 같은 트랜잭션으로 연결합니다. recovery 해제 승인은 별도 복구 재개 기능의 후속 범위입니다. 저장 함수를 단독 호출해 출제 보류를 해제하거나 계산·게시 완료로 표시하지 않습니다. 현재 출제 차단 계약은 그대로 유지합니다.

전체 백업/격리 복원은 새 상태도 보존하고, 복원 준비·새 FULL은 값을 지우거나 최신으로 확정하지 않습니다. 복원된 값은 재계산/게시 검사를 통과하기 전까지 신뢰하지 않습니다. 실제 검증 결과는 구현 계획과 운영 문서에 기록합니다.

### 3.12 replay 점유와 일관된 계산 입력 확보의 구현 계약

4-C-10은 **등록된 작업 → 실행 점유 → 일관된 입력 확보 → 향후 계산/최종 게시** 중 점유와 입력 확보를 구현합니다. 기존 `learning_replay_jobs`의 target·token·lease·복구 epoch를 사용하며 새 migration·설정·운영 의존성을 추가하지 않습니다. 앱 기동·GET·폴링·새 FULL에 실행기를 자동 연결하지 않으며 이번 내부 함수 호출만으로 계산 결과나 출제 허가를 게시하지 않습니다.

`claim_learning_replay(session, job_id)`는 호출자 소유의 명시적 루트 트랜잭션에서 `learning_control → job` 순서로 잠급니다. 정상 QUEUED/RETRY_WAIT의 다음 실행 시각이 됐거나 RUNNING의 lease가 만료된 경우, 현재 source version·복구 epoch와 등록된 모든 scope의 head 벡터를 고정해 새 UUID token과 DB 시각 기준 60초 lease를 발급합니다. claim 전후의 지식 변경은 이후 입력 읽기와 최종 게시에서 재검사하며 Vault/scope 쓰기 잠금을 뒤늦게 얻지 않습니다. 새 이벤트 등록은 종전처럼 기존 실행의 target·token·lease를 바꾸지 않습니다. 만료 회수나 반납 후의 새 claim은 같은 작업 ID에 새 token과 최신 target을 고정할 수 있습니다.

- 유효 lease의 실행, 아직 이른 QUEUED/RETRY_WAIT와 최종 SUCCEEDED/FAILED/CANCELLED, 재계산 필요가 없는 작업은 None을 반환하고 변경하지 않습니다. 작업이 없으면 `JOB_NOT_FOUND`이며 자동 등록하지 않습니다.
- 전역 복원 보류는 `RECOVERY_REQUIRED`, job/control epoch 불일치·비정상 보류 상태·미래 target은 `REPLAY_STATE_CONFLICT`로 거부합니다. 만료·재시작·새 FULL로 보류를 우회하지 않습니다.
- `renew_learning_replay`는 같은 token/target/epoch와 유효한 기존 lease만 60초로 갱신합니다. `release_learning_replay`는 같은 소유권을 확인해 RETRY_WAIT로 반납하고 token/lease를 해제하며 target·다음 실행 시각·ID/생성 시각은 보존합니다. 다음 claim은 그 시각을 다시 검사합니다. 만료 RUNNING 회수에는 대기 상태의 예약 시각 대신 lease 만료를 사용합니다.
- 점유는 발급한 새 lease, 갱신/반납은 기존 lease가 DML 뒤에도 만료되지 않았는지 DB 시각으로 확인합니다. 만료/교체는 `EXECUTION_REPLACED`이며 호출자는 오류 시 전체 rollback해야 합니다. 내부 commit은 하지 않습니다.

반환하는 불변 `LearningReplayClaim`에는 job ID·token·target source·epoch·head 벡터가 있습니다. token은 기본 repr에서 숨깁니다. 벡터는 `(vault_id, scope_key, current_import_id)`를 안정 순서로 담으며 head가 없는 scope도 포함합니다. 단순하고 보수적인 전역 비교로서 다른 scope 추가/새 head도 입력 재확인을 요구할 수 있습니다. 이 ticket과 읽은 전체 이벤트를 DB에 중복 영속화하지 않습니다. 프로세스가 사라지면 기존 원본/작업을 보존하고 lease 만료 뒤 새 점유로 다시 읽습니다.

[learning_replay_input.py](../../backend/src/personal_learning_app/learning_replay_input.py)의 `load_learning_replay_input(engine, claim)`은 별도의 PostgreSQL 연결에서 `REPEATABLE READ`·`READ ONLY` 트랜잭션을 직접 소유합니다. 첫 데이터 조회로 고정된 같은 snapshot에서 control·job·head와 전체 이벤트/응답/결과/문항을 읽습니다. token/target/epoch·그 조회 시점의 lease·전역 복원 보류를 확인하며 source나 head가 claim과 다르면 `REPLAY_INPUT_CHANGED`로 거부합니다. 다른 READ COMMITTED SELECT들을 조합하지 않습니다.

이벤트는 기존 저장 검증을 재사용해 원래 응답·확정 결과·단위/Recipe·당시 파라미터/난도/확신도·접수 시각/순번과 대조합니다. source version 1~target의 연속성과 전체 수를 확인하고 응답당 GRADED 뒤 EXCLUDED를 하나의 최종 입력으로 결합합니다. EXCLUDED 뒤의 새 효력은 거부하며 미채점 점수를 0으로 바꾸지 않습니다. 같은 응답을 두 번 계산하지 않고 반환 tuple을 원래 접수 순번으로 정렬합니다. 영구 무효 문항에 제외 이벤트가 없거나 version이 누락되면 `LEARNING_EVENT_MISSING`, 재현 불가능하거나 불일치하는 입력은 `LEARNING_INPUT_INVALID`로 거부합니다. 임의 backfill·현재 설정 대입·과거 점수 변경을 하지 않습니다.

읽기 결과 `LearningReplayInput`은 ticket·읽기 확인 DB 시각·불변 `LearningObservation` tuple만 포함합니다. 성공/오류 모두 연결/트랜잭션을 닫으며 ORM 객체·열린 연결·잠금을 반환하지 않습니다. 전체 replay CPU 계산은 이 함수 반환 뒤 3.13의 서비스가 기존 순수 계산기로 수행합니다.

예를 들어 target=1을 읽는 동안 새 EXCLUDED 이벤트가 source=2로 commit돼도 읽기는 snapshot의 source=1·기존 원본을 함께 반환하며 source=1과 새 제외 상태를 섞지 않습니다. 같은 ticket으로 다음 읽기를 시작하면 변경을 거부합니다. **반환 직후에도 source/head·소유권/lease가 바뀔 수 있으므로 읽기 성공은 현재 게시 허가가 아닙니다.** 읽기 도중 다른 연결이 갱신한 lease를 과거 snapshot 값으로 다시 판정하지 않으며, 3.13의 최종 게시 서비스가 새 트랜잭션에서 현재 source/head·token/lease/epoch를 모두 재검사해야 합니다.

이 단계는 저장된 제외 이력과 입력의 재현성을 확인합니다. scope의 일시적인 SYNCING/BLOCKED·비활성화만으로 과거 성공을 지우지 않으며, 현재 지식 대조·알고리즘 실행·최종 게시는 3.13에서 연결합니다. import의 원자적 무효화 연결·실패/REQUIRES_REVIEW 분류·작업 재개 CLI·HTTP/UI와 자동 실행기는 후속 범위입니다. 새 공개 경로에서 이 입력을 최신 학습 결과로 직접 사용하지 않습니다. 백업/격리 복원과 복원 보류는 기존 작업·원본 보존 계약을 유지합니다.

### 3.13 replay 계산과 최종 게시의 구현 계약

4-C-11은 **점유 → 일관된 원본 읽기 → 연결 밖의 전체 계산 → 최신 조건 검사 → 원자적 게시**를 내부 서비스로 연결합니다. 목적은 지연 채점·제외 이후의 숙련도와 복습 일정·공유 Recipe를 원래 접수 순서로 재계산하고, 오래된 실행이나 일부만 저장된 결과가 최신 상태가 되지 않도록 하는 것입니다. 새 migration·외부 호출·설정을 추가하지 않습니다.

[learning_replay_publication.py](../../backend/src/personal_learning_app/learning_replay_publication.py)의 `calculate_learning_replay(engine, claim)`은 기존 읽기 전용 snapshot 함수를 호출하고 연결이 반환된 다음 `replay_learning`을 실행합니다. 불변 `LearningReplayCalculation`은 입력 snapshot과 계산 결과를 함께 전달합니다. 계산 중에는 전역 잠금·DB 연결을 점유하지 않으며 결과를 DB에 중간 저장하지 않습니다. 프로세스가 종료되면 원본과 작업을 보존하고 lease 회수 후 다시 계산합니다.

`publish_learning_replay(session, calculation)`은 **이 서비스가 만든 계산 객체만 받는 내부 함수**이며 클라이언트가 제공하는 projection을 접수하는 API가 아닙니다. 결과의 기존 형식·범위 검사와 입력의 유효 응답에 대한 단위별/Recipe별 수량 대조를 잠금 전에 수행합니다. 이 대조는 임의 결과의 수학적 진위를 인증하는 기능이 아니며, 계산 입력과 결과를 다른 실행의 값으로 조립하지 않아야 합니다. 전체 순수 계산을 게시 잠금 안에서 다시 실행하지 않습니다.

호출자는 별도의 명시적 루트 트랜잭션을 열고 이 함수와 즉시 commit만 수행합니다. 미flush insert/delete/실제 변경이 있으면 `PENDING_QUIZ_CHANGES`로 거부합니다. scope 등록·import·다른 업무 쓰기를 같은 게시 트랜잭션에 앞서 섞지 않습니다. 잠금과 검사는 다음 순서를 따릅니다.

1. `knowledge_vaults` 등록 테이블의 SHARE 잠금으로 새로운 Vault/scope 등록을 잠시 막습니다. 기존 Vault도 등록 코드가 이 테이블에 INSERT ON CONFLICT를 수행하므로 scope 추가의 phantom까지 차단합니다. 전역 head 벡터 검사 중 등록이 빠지는 것을 막는 초기 전역 replay의 비용이며, CPU 계산 시간에는 잡지 않습니다. `knowledge_scopes` 테이블의 SHARE 잠금은 쓰지 않습니다. import가 Vault 행을 잡고 scope를 쓰는 순서와 교착할 수 있기 때문입니다.
2. 전체 Vault 행을 안정 ID 순서, scope 행을 별칭 순서로 잠그고 `learning_control → replay job`을 잠급니다. import·scope 설정 변경·복원 준비와 같은 순서를 유지합니다.
3. 현재 RUNNING/token/target/lease/recovery epoch와 전역 복원 보류를 확인합니다. 현재 source version과 전체 scope head 벡터가 입력 ticket과 다르면 `REPLAY_INPUT_CHANGED`로 거부합니다. 등록된 다른 scope의 변경도 재계산을 요구하는 보수적 전역 비교입니다.
4. 계산에 기여하는 각 응답의 모든 고정 핵심 Claim을 원본 snapshot과 대조하고 현재 지식의 내용 hash·개념/Vault identity·검증·차단을 확인합니다. 동일 내용의 새 FULL·정상 재검증 revision은 허용합니다. scope의 일시적인 차단·비활성화와 시간 경과에 따른 근거 만료는 이미 수락한 학습 효과를 철회하지 않으므로 새 출제 게이트의 해당 사유만 무시합니다. 현재 출제 허용 상태를 바꾸지는 않습니다.
5. 전체 단위/Recipe 상태를 교체하고 `published_source_version=target`, `projection_rebuild_required=false`, job의 SUCCEEDED와 token/lease 해제를 같은 트랜잭션에 기록합니다. DML 뒤에도 기존 lease가 유효한지 DB 시각으로 확인합니다. source version·접수 순번·원본 점수/응답/이벤트·작업 ID/다음 실행 시각·recovery_required는 변경하지 않습니다.

이 게시 함수 자체는 내용 변경·Claim 제거·검증 철회·차단 또는 고정 근거 손상으로 과거 효력을 확정할 수 없으면 `REPLAY_KNOWLEDGE_PENDING`으로 **게시만 보류**합니다. 기존 projection과 원본을 보존하며 임의로 EXCLUDED 이벤트를 만들지 않습니다. 3.21에서 import와 영구 무효화·EXCLUDED를 원자적으로 연결했으므로 정상 import가 확정한 영구 무효 응답은 최신 replay의 계산에서 제외합니다. 학습 선언 불일치·고정 근거 손상처럼 제외를 확정하지 못한 경우는 계속 게시를 보류합니다. 이미 EXCLUDED된 응답은 현재 지식이 회복돼도 부활시키지 않습니다.

예를 들어 source=1의 계산 도중 제외 이벤트로 source=2가 되면 이전 계산의 게시는 실패하고 기존 미완료 job과 필요 표시가 남습니다. 소유권이 유효하면 기존 반납 함수로 RETRY_WAIT에 돌린 뒤 같은 job을 최신 target으로 다시 점유·계산할 수 있습니다. 만료 실행은 새 점유자가 회수하며 오래된 token의 반납·게시를 거부합니다. source=2의 전부 제외된 빈 결과도 정상 게시하여 두 projection을 함께 비웁니다.

함수는 내부 commit·예외 무시·자동 재시도를 하지 않습니다. 오류나 commit 실패 시 호출자가 전체 rollback해야 하며 두 projection·게시 version·작업 종료가 일부만 남아서는 안 됩니다. 자동 실행·일반 오류 뒤 재시도는 3.20에서 연결하며, 별도 최종 실패/REQUIRES_REVIEW 분류·복원 재개 CLI·API/UI 연결은 후속 범위입니다. 복원 준비는 게시 값을 보존하되 다시 계산 보류로 두고 완료된 replay job을 재개하지 않습니다. 새 FULL·계산 성공만으로 전역 복원 보류를 해제하지 않습니다.

### 3.14 생성 작업 점유와 lease 회수의 구현 계약

4-D-1은 저장된 생성 job에 **실행 점유 → 갱신 또는 반납 → 만료 시 새 실행 회수**를 연결합니다. 두 실행자가 같은 작업을 동시에 진행하거나 오래된 실행이 비공개 문항을 저장하지 못하게 하면서, 이미 검증한 초안과 고정 입력·재시도 일정을 보존하는 것이 목적입니다. 새 migration·설정·의존성은 없으며 외부 호출·자동 실행·공개 API를 연결하지 않습니다.

[quiz_generation_execution.py](../../backend/src/personal_learning_app/quiz_generation_execution.py)는 job ID를 지정하는 최소 내부 함수입니다. 기존 문항 저장과 같은 `learning_control → daily_session → job` 잠금·날짜/계획 검증을 재사용합니다. 큐를 스캔하거나 job 잠금을 먼저 보유한 dispatcher에서 그대로 호출하는 함수가 아닙니다. 3.20의 큐 실행기는 같은 잠금 순서로 행을 확보한 뒤 이 함수를 호출하며, job 잠금을 먼저 획득한 상태에서 앞 순서의 잠금을 기다리지 않습니다. 점유/갱신/반납은 외부 호출 전에 짧은 명시적 루트 트랜잭션에서 수행하며 내부 commit은 하지 않습니다.

- `claim_generation(session, job_id)`는 실행 시각이 된 QUEUED/RETRY_WAIT 또는 lease가 만료된 RUNNING을 같은 작업 ID에 새 UUID token으로 점유합니다. DB 시각 기준 60초를 부여하되 당일 세션 deadline을 넘기지 않습니다. job과 세션의 생성 상태를 함께 RUNNING으로 바꾸고 불변 `GenerationExecutionClaim`에 job ID·기본 repr에서 숨긴 token·현재 recovery epoch를 반환합니다.
- 아직 실행 시각이 이르거나 유효 lease의 RUNNING, BLOCKED_BY_BUDGET/BLOCKED_BY_RECOVERY와 최종 SUCCEEDED/FAILED/CANCELLED/EXPIRED는 None을 반환하고 변경하지 않습니다. 보류 작업의 승인 timestamp가 점유 허가를 대신하지 않으며 이번 함수가 예산/복구 보류를 재개하지 않습니다.
- 전역 복원 보류는 `RECOVERY_REQUIRED`, 재계산 필요 또는 source/published version 불일치는 `LEARNING_STATE_PENDING`으로 거부합니다. 이 version 조건은 기존 슬롯·비공개 문항 저장의 공유 잠금 검사에도 적용합니다. 점유 후보의 job/control epoch가 다르면 `EXECUTION_REPLACED`이며, 세션과 job의 생성 상태가 다르면 `SESSION_STATE_CONFLICT`입니다.
- `renew_generation`은 같은 token·epoch·유효한 기존 lease와 당일 RUNNING 상태만 갱신하며 자정 상한을 유지합니다. `release_generation`은 같은 소유권의 job과 세션을 함께 RETRY_WAIT로 돌리고 token/lease를 해제합니다. 두 함수 모두 기존 다음 실행 시각을 바꾸지 않으며, RUNNING 만료 회수는 그 시각 대신 lease를 기준으로 합니다.
- job ID·생성 시각·입력 snapshot·단위/Recipe·슬롯·VALIDATED 문항과 전체 Claim·recovery 승인 정보·재시도 시각을 재작성하지 않습니다. 아직 없는 호출 시도/품질 회차를 만들거나 소진을 초기화하지 않습니다. 반납 뒤 재점유도 같은 작업과 초안을 이어갑니다.
- 날짜가 바뀌면 `DATE_CHANGED`, 재현할 수 없는 계획은 `GENERATION_PLAN_INVALID`, 없는 작업은 `JOB_NOT_FOUND`입니다. 전날 작업을 자동 만료/정리하는 기능은 후속 생성 서비스 범위입니다. 점유·갱신·반납만으로 과거 작업을 새 날짜에 실행하지 않습니다.

점유는 새 lease, 갱신/반납은 기존 lease가 DML 뒤에도 유효한지 DB 시각으로 확인하며 날짜도 다시 검사합니다. 만료·교체된 실행은 `EXECUTION_REPLACED`이고 호출자는 날짜 변경·DB/commit 오류를 포함한 모든 실패에서 전체 rollback해야 합니다. 세션 생성 상태와 작업 상태·token/lease가 일부만 남아서는 안 됩니다. 전역 학습 보류는 갱신/반납에도 적용하며, 해당 상태가 해소될 때까지 원본과 실행을 보존합니다. 소유권이 만료되면 이후 같은 작업을 다시 점유할 수 있습니다.

새 ticket은 기존 `store_generated_item`에 token/epoch로 전달할 수 있으며, 과거 실행의 저장은 거부하고 새 실행의 동일 초안 저장은 기존 문항으로 수렴합니다. 이 ticket은 현재 지식 게이트 통과·비용 예약·외부 호출/문항 공개 허가가 아닙니다. 현재 근거/시도 검사·호출·재시도/마감·기존 작업 자동 실행은 3.15~3.20에서 연결합니다. Today GET/POST·복원 재개는 후속 범위이며 기동·GET·새 FULL로 새 생성 작업을 등록하지 않습니다.

### 3.15 생성 요청과 호출 시도 영속화의 구현 계약

4-D-2는 **고정 생성 계획 → 논리 요청/슬롯별 품질 회차 등록 → 실제 호출 전 시도 시작 기록 → 정규화 결과 또는 안전한 오류 기록**을 내부 저장 함수로 연결합니다. 목적은 프로세스 종료·lease 회수·동일 요청 재전송으로 요청 ID와 입력이 바뀌거나 통신/품질 한도가 초기화되지 않게 하는 것입니다. 실제 클라이언트 호출·현재 게이트/비용 허가·자동 실행/재시도와 공개 API는 후속 범위입니다.

`0015_generation_requests` migration은 빈 테이블 세 개와 이력 보호 trigger만 추가합니다. 기존 작업/슬롯/초안·점수·학습 상태를 바꾸거나 과거 호출을 추정해 seed하지 않습니다. [quiz_generation_requests.py](../../backend/src/personal_learning_app/quiz_generation_requests.py)는 기존 RUNNING 생성 작업의 control→세션→job 잠금·당일/계획·token/lease/epoch 검사를 재사용합니다. 호출자는 명시적 루트 트랜잭션에서 성공을 commit한 후 연결을 반환하고 외부 클라이언트를 실행해야 하며, 오류 시 전체 rollback합니다. 함수가 호출이나 commit을 대신하지 않습니다.

| 저장 대상 | 구현한 계약 |
|---|---|
| `generation_requests` | UUID 논리 request ID, 생성 job FK, strict `QuizGenerationRequest` 전체 snapshot과 SHA-256 입력 hash, DB 생성 시각입니다. hash는 Unicode를 유지한 UTF-8 JSON의 정렬된 객체 key·최소 공백 표현으로 계산하며 배열 순서를 보존합니다. UUID/purpose/schema version·hash 형식은 CHECK로 검사합니다. |
| `generation_request_slots` | request/slot FK, `(request_id, slot_id)` PK, `(slot_id, quality_round)` UNIQUE와 1~3 회차 CHECK입니다. 품질 회차는 슬롯별 이력에서 파생하며 job나 슬롯의 가변 카운터를 초기화하지 않습니다. |
| `generation_attempts` | UUID 시도 ID, request FK, 1~3의 통신 번호·실행 token/epoch·시작/완료 시각·STARTED/RESPONDED/FAILED·정규화 결과 또는 안전한 오류 code·Retry-After와 재시도 최소 시각입니다. `(request_id, attempt_no)`는 UNIQUE입니다. STARTED는 결과가 없는 사용된 시도이며 미호출/무료라고 추정하지 않습니다. |

요청/슬롯 회차는 UPDATE/DELETE를 거부합니다. 시도는 식별자·번호·소유권·시작 시각을 고정하고 STARTED에서 최초 RESPONDED/FAILED로 한 번만 전환할 수 있습니다. 확정 결과 변경·시도 DELETE도 trigger가 거부합니다. FK에 CASCADE 삭제를 넣지 않으며 이력 삭제로 한도를 되살리지 않습니다.

- `register_generation_request(session, claim, request_id, slot_nos)`는 기존 고정 계획에서 명시한 1~4개 슬롯만 정렬해 요청을 구성합니다. 중복/잘못된 슬롯·저장되지 않은 슬롯·기존 문항/종료 슬롯·불변 Claim 출처 불일치를 거부합니다. 같은 ID/입력은 기존 요청으로 수렴하고 ID를 다른 job/슬롯 입력에 재사용하면 `GENERATION_REQUEST_CONFLICT`입니다. snapshot과 hash, request/slot/job 소속을 읽을 때도 대조합니다.
- 최초 품질 요청은 round=1입니다. 이 회차 등록은 검증 실패 횟수 자체를 뜻하지 않습니다. 다음 품질 요청은 종전 요청의 **정상 응답과 해당 슬롯의 검증 실패**가 영속화된 경우에만 round+1을 할당합니다. 성공 슬롯은 재생성하지 않습니다. 아직 시도 없음·결과 없는 STARTED·통신 실패/영구 오류에는 `QUALITY_RETRY_NOT_ALLOWED`이며, 세 번째 품질 회차 뒤에는 `QUALITY_ATTEMPTS_EXHAUSTED`입니다. 회당 4슬롯은 하루 계획 수 상한이 아닙니다.
- `begin_generation_attempt(session, claim, request_id, attempt_id)`는 시작 전에 새 번호와 소유권을 저장하고 관련 슬롯을 GENERATING으로 바꿉니다. 불변 반환값은 요청·시도 ID/번호와 `created`를 포함합니다. 같은 시도 ID·요청·소유권의 재전송은 `created=false`이며 새 호출을 뜻하지 않습니다. 다른 실행에서 같은 시도 ID를 재사용하면 `GENERATION_ATTEMPT_CONFLICT`입니다. 같은 실행의 미완료 시도에 새 키를 주어 병렬 호출하지 못하게 합니다.
- lease 회수 후 다른 token은 기존 STARTED를 지우거나 완료로 추정하지 않고 새 시도 ID/다음 번호로 진행할 수 있습니다. 시작한 시도 세 번은 결과가 없어도 `COMMUNICATION_ATTEMPTS_EXHAUSTED`로 제한합니다. 정상 응답 뒤의 같은 요청 재호출·이미 다음 품질 요청에 편입된 옛 요청의 실행을 거부합니다. batch는 슬롯 수와 무관하게 통신 시도 한 건입니다.
- `finish_generation_attempt`는 현재 소유권으로 최초 결과를 확정합니다. 기존 `GenerationResult`·문항 검증을 재사용해 요청 슬롯 전체를 중복 없이 성공/실패로 나눈 결과를 저장합니다. 부분 성공 문항도 원본 출력으로 보존하며 이후 문항 저장 서비스가 이어받을 수 있습니다. 결과 저장 자체가 문항 공개나 현재 출제 허가를 뜻하지 않습니다.
- INVALID_OUTPUT/OUTPUT_TOO_LARGE는 응답 구조 검증 실패로 해당 요청 슬롯 전체의 품질 실패를 기록합니다. TIMEOUT/TRANSIENT_ERROR/RATE_LIMITED는 통신 실패이고 남은 시도에 한해 완료 DB 시각+2초/4초와 Retry-After 중 늦은 시각을 최소 재시도 시각으로 저장합니다. 아직 이르면 `GENERATION_RETRY_NOT_DUE`입니다. scheduler의 bounded jitter·job 반납/예약 시각 연결은 후속이며 이 시각보다 일찍 호출할 수는 없습니다. NOT_CONFIGURED/PERMANENT_ERROR와 대역 계약 오류는 같은 요청의 추가 시도를 막습니다.
- 같은 상태·정규화 결과·오류 code/Retry-After의 재전송은 최초 완료 시각/결과를 그대로 반환합니다. 상충 결과는 `GENERATION_ATTEMPT_CONFLICT`입니다. 오래된 token·만료·복원 보류의 최초 결과는 거부하고 STARTED 이력과 사용한 번호를 보존합니다. 실제 비용/미확정 usage와 오래된 실행의 정산은 5단계에서 별도로 연결하며 미확정 시도를 무료로 단정하지 않습니다.

예를 들어 요청 R1이 Q1/Q2를 한 번 호출해 Q1 성공·Q2 실패로 끝나면, R1의 결과와 Q1을 보존하고 Q2만 round=2의 R2로 등록합니다. 반면 R1의 통신 세 번이 모두 결과 없이 끝나면 R2로 한도를 초기화할 수 없습니다. 서버가 STARTED 직후 종료돼도 새 실행은 같은 R1과 입력으로 다음 통신 번호를 사용합니다.

이 단계의 요청은 기존 명시적 SCRIPTED 계획만 사용합니다. BUDGET_UNAVAILABLE는 시도 결과로 기록하지 않으며, 비용 허용/예약 실패는 STARTED 이전의 호출 허가 단계에서 처리해야 합니다. 비용·설정·현재 지식/문항 gate·품질 추가 검사·스케줄링·작업 최종 상태/부분 공개·복원 재개는 후속 서비스 책임입니다. 기동·GET·새 FULL·설정 저장에 자동 등록/실행을 연결하지 않습니다. 읽기 함수는 미등록에 None을 반환하고 autoflush·자동 등록을 하지 않으며 비공개 snapshot을 브라우저 DTO로 내보내지 않습니다.

### 3.16 대역 생성 호출과 비공개 초안 저장의 구현 계약

4-D-3은 이미 점유한 생성 작업에서 **현재 출제 조건 검사 → 요청/시도 commit → 연결 반환 → 대역 한 번 호출 → 결과와 비공개 초안 commit**을 연결합니다. [quiz_generation_service.py](../../backend/src/personal_learning_app/quiz_generation_service.py)의 `generate_scripted_drafts`는 Engine·현재 claim·명시적 요청/시도 ID와 슬롯 목록을 받으며, 각 DB 단계에서 독립 Session과 루트 트랜잭션을 사용합니다. 동기 DB 작업은 `asyncio.to_thread`에서 수행하고 외부 응답 대기에는 연결·잠금을 보유하지 않습니다. 반환값은 ORM 객체·문항 정답 대신 시도 상태·초안 ID·실패 슬롯·안전한 오류 code와 이번 실제 호출 여부 `called`입니다.

이 함수는 개발/테스트에서 명시적으로 주입한 기존 `ScriptedLearningLlmClient`만 허용합니다. 미설정·다른 구현체·운영 환경은 DB 접근 전에 거부하고, 허용 여부는 bool인 `budget_allowed`로 매 호출 명시합니다. false면 STARTED나 요청을 생성하지 않는 `BUDGET_UNAVAILABLE`입니다. 이 입력은 무료 대역의 허용/차단 fixture이며 실제 월 예산 예약·제공자 설정이 아닙니다. 실제 `LearningLlmClient` 구현체의 조립과 비용 계약은 5단계에서 연결하며 임의 client나 대역을 운영의 fallback으로 사용하지 않습니다.

준비와 결과 반영은 replay 최종 게시와 공통 `lock_knowledge_state`를 사용해 `knowledge_vaults` SHARE 테이블 잠금 → 정렬된 Vault 행 → scope 행 → control → 세션 → job 순서를 유지합니다. 잠금 구간만 공유하며 출제 게이트와 과거 학습 효과의 효력 판정은 각 서비스에 둡니다. 새 Vault 등록의 phantom·import·scope 설정 변경과 짧은 DB 구간을 직렬화합니다. 현재는 단일 관리자 앱의 단순한 잠금 순서를 우선해 전체 Vault/scope를 잠그며, 대역 호출 전 commit으로 모두 해제합니다. 새 dispatcher도 job/control 잠금을 먼저 보유한 Session에서 이 서비스를 호출하지 않습니다.

출력에서 인용한 Claim뿐 아니라 선택 슬롯에 제공한 모든 Claim을 검사합니다. 원래 불변 Claim 버전과 현재 `claim_eligibility`를 재사용해 scope 준비·공부 선언·학습 목표·검증·만료·차단과 개념/내용 hash를 대조합니다. 이 출제 검사에서는 replay의 과거 효과 보존과 달리 scope 비활성화·동기화 보류·근거 만료도 허용하지 않습니다. 내용과 개념이 같은 정상 재검증/new FULL은 허용하되 요청과 문항의 원래 근거 revision을 바꾸지 않습니다. 현재 조건은 STARTED 등록 전후와 정상 출력의 초안 저장 전후에 확인하고, 마지막에 날짜·token/lease/epoch를 다시 검사합니다.

대역 호출 timeout은 30초, commit 여유는 15초입니다. 신규 시도의 준비 시 남은 lease가 45초보다 짧으면 기존 갱신 함수를 사용합니다. STARTED 쓰기·최종 근거/실행 경계 검사가 끝난 commit 직전에도 45초 여유를 다시 확인합니다. 준비 중 지연이나 자정 상한 때문에 시간이 부족하면 `GENERATION_CALL_WINDOW_TOO_SHORT`로 요청/시도·lease 변경을 포함한 준비 전체를 rollback하고 호출하지 않습니다. 기존 시도 재전송은 새 호출이 아니므로 이 45초 검사와 갱신을 적용하지 않습니다. 실제 제공자의 timeout·lease는 5단계에서 별도 확인합니다.

같은 시도 ID의 반복 호출은 저장 계층의 `created=false`를 따라 대역을 다시 실행하지 않습니다. 미완료면 STARTED 요약, 완료됐다면 기존 결과/초안 ID를 반환하며 lease도 불필요하게 갱신하지 않습니다. caller는 통신 재시도에 같은 요청 ID와 새 시도 ID를, 정상 품질 실패 뒤에는 실패 슬롯만 새 요청 ID로 전달합니다. 이 함수가 ID를 자동 발급하거나 반복 호출·대기·job 예약을 대신하지 않습니다.

정규화된 오류와 timeout은 기존 원장에 기록하며, 정상 결과와 성공 슬롯의 문항/전체 근거·VALIDATED 변경은 한 트랜잭션에서 저장합니다. 일부 슬롯만 실패하면 성공 초안을 보존합니다. 결과 저장·문항/근거 INSERT·commit 실패 또는 성공 출력의 현재 근거/실행 효력 상실은 해당 결과 트랜잭션 전체를 rollback하여 이미 commit한 STARTED만 남깁니다. 외부 호출이 없었다고 추정하거나 번호를 되돌리지 않습니다. 호출 중 취소·예상하지 못한 예외도 STARTED를 보존하고 자동 재시도하지 않습니다. thread에서 이미 진행 중인 짧은 DB 트랜잭션은 caller의 취소와 별개로 끝날 수 있으므로 재전송은 같은 ID로 저장 상태를 확인합니다.

이 호출 서비스는 job RUNNING과 비공개 초안을 유지합니다. 재시도 판정/예약은 3.17, 최종 마감과 공개 직전 fingerprint 검사는 3.18의 별도 내부 함수로 연결합니다. 생성 결과의 저장 전 중복/최근 노출 품질 검사는 3.19에서 연결했습니다. 자동 실행기는 3.20에서 연결하며 HTTP 공개·Today API·복원 재개는 후속 범위입니다. import 무효화와 현재 공개 게이트를 연결하기 전에는 초안을 사용자에게 공개하지 않습니다. 기동·GET·새 FULL·설정 저장은 새 생성 job을 등록하지 않습니다. 이미 등록된 허용 작업은 3.20의 실행기가 처리하며 새 migration·운영 명령은 없습니다.

### 3.17 생성 재시도 판정과 영속 예약의 구현 계약

4-D-4는 **현재 원장 판정 → 다음 요청/시각 저장 → 같은 job을 RETRY_WAIT로 반납 → 예정 시각 이후 새 점유 → 저장된 요청으로 호출**을 내부 함수로 연결합니다. [quiz_generation_retry.py](../../backend/src/personal_learning_app/quiz_generation_retry.py)는 기존 요청·슬롯 회차·시도와 `job.next_run_at`을 재사용하며 새 테이블·migration·작업 ID를 만들지 않습니다. 자동 실행 루프·sleep·HTTP·유료 호출을 실행하지 않습니다.

`inspect_generation_continuation(session, claim)`은 현재 점유자의 원장을 읽어 다음 동작을 반환합니다. 요청 등록·시도 시작·난수 추첨·예약·상태 변경을 하지 않습니다. `schedule_generation_continuation(session, claim)`은 같은 판정을 사용해 필요한 논리 요청과 다음 실행 시각을 저장하고 기존 반납 함수로 job/세션을 함께 RETRY_WAIT로 바꿉니다. 둘 다 명시적 루트 트랜잭션에서 호출하며 오류와 commit 실패는 전체 rollback합니다. 공통 Vault/scope → control → 세션 → job 잠금과 원래 계획/Claim 버전·현재 날짜·token/lease/epoch·학습/복원 보류 검사를 재사용합니다. dispatcher가 먼저 job/control 잠금을 보유한 상태에서 호출하지 않습니다.

| 동작 | 의미와 저장 여부 |
|---|---|
| `IN_PROGRESS` | 같은 실행 token의 STARTED가 있습니다. 진행 중 호출을 중복 실행하거나 lease를 반납하지 않으며 예약/제외도 저장하지 않습니다. 취소 여부를 원장만으로 추정하지 않습니다. |
| `CALL` | 기존 요청 ID와 슬롯 목록을 이어갈 수 있습니다. `next_run_at`은 원장의 최소 시각과 저장된 job 시각 중 늦은 값이며, 판정 자체가 현재 호출 허가는 아닙니다. |
| `NEW_REQUEST` | 요청이 없는 초기 슬롯 또는 정상 응답에서 품질 실패한 슬롯입니다. 최대 4개씩 등록 대상으로 반환합니다. 이미 만들어진 미시작 요청이 있으면 새 ID보다 먼저 재사용합니다. 미시작 요청의 시각은 생성 감사 시각이 아닌 저장된 job.next_run_at을 사용합니다. |
| `RETRY_WAIT` | 예약이 저장됐습니다. 선택한 요청 ID·슬롯과 다음 실행 시각을 반환하며 job/세션 생성 상태는 RETRY_WAIT, token/lease는 NULL입니다. 실제 시도 ID는 다음 호출 단계에서 명시합니다. |
| `COMPLETE` | 새 호출 대상이 없습니다. 예약 함수는 소진/영구 오류 슬롯을 EXCLUDED로 바꿀 수 있지만 job/세션의 성공·부분·실패·공개 상태를 확정하지 않습니다. 현재 점유는 후속 마감 서비스가 이어받습니다. |
| `DEADLINE` | 다음 호출 시각에 timeout+commit 여유를 확보할 수 없습니다. 새 요청·예약·슬롯 제외를 저장하지 않고 마감을 후속 서비스에 맡깁니다. 날짜가 이미 바뀌었으면 기존 DATE_CHANGED 검사로 거부합니다. |

선택 순서는 현재 실행의 미완료 호출 보류 → 저장된 미시작 요청(가장 앞선 슬롯) → 미등록/품질 실패 슬롯 최대 4개 → 남은 통신 재시도(원장 최소 시각, 슬롯 번호, 요청 ID 순)입니다. VALIDATED 슬롯의 초안은 유지하고 다시 생성하지 않습니다. 정상 결과가 원장에 있지만 초안이 없는 불완전 상태는 `GENERATION_DRAFT_PENDING`으로 보류하며 새 호출로 덮어쓰지 않습니다. COMPLETE/DEADLINE은 사용자 진행 상태나 공개 상태가 아니며 반환값을 세션 SUCCEEDED/FAILED로 바로 노출하지 않습니다.

TIMEOUT/TRANSIENT_ERROR/RATE_LIMITED의 다음 통신 시도는 같은 요청 ID·입력을 사용합니다. 1·2번째 실패에는 완료 시각 기준 2초·4초에 `[0, 1]`초의 bounded jitter를 더하며 원장의 `retry_not_before`와 기존 job 시각·현재 DB 시각보다 이르게 예약하지 않습니다. 긴 Retry-After가 있으면 원장의 최소 시각이 우선합니다. 결과 없는 이전 token의 STARTED도 사용한 시도로 세며 회수 뒤 같은 요청의 다음 번호만 허용합니다. 동일 token의 STARTED에는 추가 예약하지 않습니다.

jitter는 선택한 예약을 저장할 때만 추첨하고 최종 시각을 `next_run_at`에 보존합니다. 예를 들어 10:00:00의 첫 TIMEOUT에 jitter 0.75초면 10:00:02.750000에 예약합니다. Retry-After가 10초면 10:00:10을 사용합니다. 새 Session·회수 후의 판정은 이 시각을 다시 추첨하지 않습니다. RETRY_WAIT에서는 원장 쓰기가 허용되지 않고, 다음 점유 뒤에도 생성 서비스가 저장 시각 전에 새 STARTED를 등록하지 못하게 검사합니다. 오래된 ticket으로 예약을 반복하면 실행 소유권 오류로 거부하며 기존 시각과 원장을 유지합니다.

정상 응답의 품질 실패만 새 요청 ID/다음 슬롯 회차로 이어집니다. 통신 3회 소진·품질 3회 뒤 재실패·영구 오류는 EXCLUDED 대상이며 새 ID로 횟수를 초기화하지 않습니다. 원본 요청/시도·성공 초안·전체 근거를 삭제하거나 재작성하지 않습니다. 설정/예산 허가 거부처럼 호출 전 발생한 오류를 원장 부재만으로 통신/품질 실패라고 추정하지 않으며, BLOCKED_BY_BUDGET/BLOCKED_BY_RECOVERY는 예약 함수로 자동 해제하지 않습니다. 설정·예산 차단의 실행기 연결은 후속 범위입니다.

예약 전에 선택한 요청의 현재 전체 근거를 검사하고 반납 후에도 다시 검사합니다. 예약 중 새 요청 등록·슬롯 제외·다음 시각/양쪽 상태 변경·commit·lease/날짜/근거 경계에서 실패하면 하나의 변경도 남기지 않습니다. 예정 시각에 30초 timeout과 15초 commit 여유가 당일 deadline 안에 들어와야 하며 쓰기 후 시간이 소모된 경우에도 다시 확인합니다. 대기 중 근거가 바뀔 수 있으므로 실제 호출은 기존 생성 서비스에서 재검사합니다. 복원 준비와 새 FULL은 원장·예약 시각을 보존하며 작업을 자동 재개하지 않습니다.

이 단계는 이미 저장된 계획과 materialized 슬롯을 사용합니다. 최종 성공/부분/0문항 마감은 3.18의 별도 내부 함수가 담당하며 자동 실행기는 3.20에서 연결하며 HTTP 공개·Today API·복원 재개와 실제 비용 예약은 후속 범위입니다. 기동·GET·폴링·설정 저장으로 새 생성 작업을 등록하지 않습니다.

### 3.18 생성 결과 마감과 명시적 기한 종료의 구현 계약

4-D-5는 **현재 실행/원장 검사 → 공개할 초안과 전체 근거·중복 검사 → 세션/작업 원자적 마감**을 연결합니다. [quiz_generation_finalization.py](../../backend/src/personal_learning_app/quiz_generation_finalization.py)는 이미 생성한 초안을 사용하며, 요청·시도·문항·근거 snapshot을 다시 작성하지 않습니다. 반환값은 작업/세션 ID·생성 상태·문항 ID·종료 사유이며 정답·rubric·답변 원문을 포함하지 않습니다. 두 내부 함수 모두 명시적 루트 `Session.begin()`에서 호출하고 예외나 commit 실패 시 전체 rollback합니다.

`finalize_generation(session, claim)`은 현재 날짜의 RUNNING 점유자만 사용합니다. Vault/scope → control → 세션 → job 잠금과 원래 계획·Claim 버전, token/lease/epoch·복원/학습 보류 검사를 재사용합니다. 재시도 판정의 COMPLETE이거나, 다음 호출의 최소 시각에 30초 timeout+15초 여유를 확보할 수 없을 때만 마감합니다. 현재 token의 STARTED는 자정 직전이라도 `GENERATION_NOT_COMPLETE`로 보류합니다. 남은 호출이 가능할 때도 같은 오류이며, 마감을 이유로 요청 ID·회차를 새로 만들거나 재시도를 건너뛰지 않습니다.

| 마감 조건 | job | 세션 status / generation_status | 저장 |
|---|---|---|---|
| 계획 수만큼 안전한 초안 확보 | SUCCEEDED | READY / READY | 최초 published_at, token/lease 해제 |
| 일부 초안 확보, 나머지 소진 또는 호출 시간 부족 | SUCCEEDED | READY / PARTIAL | 최초 published_at, 남은 슬롯 EXCLUDED, token/lease 해제 |
| COMPLETE이고 초안 0개 | FAILED | FAILED / FAILED | closed_at, GENERATION_EXHAUSTED, 남은 슬롯 EXCLUDED |
| 다음 호출 시간 부족이고 초안 0개 | FAILED | FAILED / FAILED | closed_at, GENERATION_DEADLINE, 남은 슬롯 EXCLUDED |

예를 들어 2슬롯 중 Q1이 성공하고 Q2의 품질 3회가 모두 실패했다면 Q1과 그 근거는 그대로 두고 Q2만 EXCLUDED로 마감하여 PARTIAL을 저장합니다. 반대로 아직 Q2를 호출할 수 있으면 조기 공개하지 않습니다. READY/PARTIAL의 공개 시각은 현 스키마의 공개 상태 표식이며 브라우저 기능을 제공한다는 뜻은 아닙니다. 자동 실행기는 3.20에서 연결하며 Today/제출 API는 후속 범위입니다. 실제 HTTP 노출 전에는 import의 영구 무효화·현재 조회/제출 게이트를 함께 연결해야 합니다.

공개 대상은 VALIDATED 슬롯의 문항입니다. 기존 문항 저장 함수의 멱등 검사로 형식·난도·파라미터를 검증하고 모든 `quiz_item_claims`의 ID/import/hash/검증 revision/전체 snapshot을 원래 슬롯과 비교합니다. 무효화된 문항·누락/불일치한 원본은 마감하지 않습니다. 현재 출제 게이트는 출력에 인용한 Claim만이 아니라 선택 슬롯에 제공한 전체 Claim에 적용하며, 동일 내용의 정상 재검증은 원본 revision을 유지한 채 허용합니다. 쓰기 뒤에도 전체 근거와 날짜·쓰기 전 lease를 다시 검사합니다.

VALIDATED만으로 호출 완료를 인정하지 않습니다. 공개 슬롯마다 가장 최근 품질 회차의 요청을 원래 계획/입력 hash와 대조하고, 그 요청의 마지막 시도가 RESPONDED이며 정규화된 성공 결과에 같은 슬롯/초안 전체 내용이 있는지 확인합니다. 현재 token의 STARTED가 있으면 GENERATION_NOT_COMPLETE, 원장 누락·미시작·실패·이전 token의 미완료·성공 항목 누락/불일치는 GENERATION_DRAFT_PENDING으로 변경 없이 보류합니다. 이전 token의 STARTED 이력이 남아 있어도 같은 요청의 마지막 시도가 정상 RESPONDED로 끝났으면 과거 이력을 보존한 채 마감할 수 있습니다.

질문 fingerprint는 질문·보기 본문을 Unicode NFKC·casefold·공백 병합으로 정규화한 뒤 정렬된 보기 본문과 함께 SHA-256으로 계산합니다. 슬롯 번호·보기 ID/순서·정답·해설·근거 ID는 비교에서 제외합니다. MCQ의 보기 본문이 바뀌면 다른 fingerprint이며, 주관식은 빈 보기 목록을 사용합니다. 동일 세션의 공개 대상끼리 또는 마지막 공개로부터 30일 미만인 문항과 중복되면 `GENERATION_QUALITY_PENDING`으로 전체 마감을 보류합니다. 정확히 30일이 지난 공개는 기간 제한에서 제외합니다. 과거 비공개 초안은 노출로 세지 않고, 한 번 공개된 뒤 무효화된 문항도 30일 비교에 포함합니다. 현재는 소규모 개인 앱이므로 기존 공개 세션의 VALIDATED 문항 데이터를 읽어 비교하며 별도 fingerprint 테이블·migration을 추가하지 않습니다.

이 단계는 이미 RESPONDED/VALIDATED로 저장된 중복 초안을 품질 실패로 소급 변경하거나 자동 재생성하지 않습니다. 중복·현재 근거 거부·영구 무효화 대기는 원본을 보존하는 차단입니다. 새 응답의 저장 전 품질 실패 처리는 3.19에서 연결했으며, 마감 검사는 기존 확정 초안에 대한 최종 방어로 유지합니다. 영구 지식 변경의 INVALIDATED/EMPTY 처리와 공개 후 응답 효력/replay는 후속 작업입니다. 일시적인 scope 비활성화·SYNCING·근거 만료도 FAILED/EMPTY로 바꾸지 않습니다.

`expire_generation(session, job_id)`는 DB 시각이 해당 세션의 서울 자정 deadline 이상인 경우에만 미공개 PLANNED의 QUEUED/RUNNING/RETRY_WAIT/BLOCKED_BY_BUDGET를 EXPIRED로 정리합니다. 만료는 현재 실행권이 아닌 날짜 경계로 판단하므로 claim을 받지 않습니다. control → 세션 → job 잠금 아래 전역 복원/학습 보류·epoch·양쪽 상태 일치를 검사하며 BLOCKED_BY_RECOVERY를 해제하지 않습니다. 세션은 ABANDONED/EXPIRED, closed_at은 원래 deadline, 사유는 GENERATION_EXPIRED입니다. token/lease만 해제하고 슬롯·초안·근거·요청/시도·next_run_at을 보존합니다. 같은 날·이미 공개/종료된 작업은 거부하며 늦은 결과가 만료 상태를 되돌릴 수 없습니다.

마감 뒤의 동일 ticket 재사용이나 반복 만료는 종료 상태 오류로 거부하고 최초 시각/결과를 보존합니다. 기존 작업의 자동 마감·만료는 3.20에 연결하며 기동·GET·새 FULL·설정 저장으로 새 작업을 만들지 않습니다. 실제 비용 예약·운영 제공자·복원 재개는 후속 범위입니다.

### 3.19 생성 결과 저장 전 품질 검사와 재시도·마감 연결의 구현 계약

4-D-6은 **새 응답의 중복/최근 노출 검사 → 통과 항목과 슬롯별 실패 저장 → 기존 예약으로 실패 슬롯만 재시도 → 전체/부분/0문항 마감**을 연결합니다. 예를 들어 두 슬롯이 같은 질문·보기를 반환하면 슬롯 1만 비공개 초안으로 보존하고 슬롯 2를 품질 실패로 기록합니다. 다음 요청은 슬롯 2만 생성하며, 세 번째 품질 회차까지 같은 문항이면 슬롯 1과 그 원장은 그대로 둔 채 PARTIAL로 마감할 수 있습니다. 모든 슬롯이 소진되면 기존 FAILED 마감을 사용합니다. 이 흐름은 내부 서비스의 순차 호출로 검증했으며, 등록된 허용 작업의 자동 처리는 3.20의 실행기에 연결했습니다.

[quiz_generation_quality.py](../../backend/src/personal_learning_app/quiz_generation_quality.py)는 3.18의 fingerprint 계산과 최근 공개 이력 조회를 생성 저장·최종 마감에서 함께 사용합니다. 판단 기준은 다음과 같습니다.

- 기존 요청/응답 검증으로 요청 슬롯의 성공·실패 분할과 문항 내용을 먼저 확인합니다. 현재 STARTED의 정상 `GenerationResult`만 품질 검사하며, 구조 오류·통신 오류의 기존 분류를 바꾸지 않습니다.
- 같은 job에 이미 VALIDATED로 저장한 초안은 후속 요청보다 우선합니다. 한 응답 안에서는 반환 배열 순서와 무관하게 슬롯 번호가 작은 항목을 먼저 채택합니다. 질문·보기 fingerprint가 같으면 뒤의 슬롯만 `INVALID_ITEM`으로 실패 처리합니다.
- 다른 job의 공개된 VALIDATED 문항 중 `published_at > 현재 시각 - 30일`인 이력을 비교합니다. 정확히 30일이 지난 문항과 공개 전 초안은 제외하고, PARTIAL 공개와 공개 뒤 무효화된 문항은 포함합니다. 문장 의미의 유사성을 판단하는 별도 LLM 호출은 하지 않습니다.
- 원래 실패 항목과 토큰 사용량을 그대로 보존하며 중복으로 탈락한 슬롯만 실패 목록에 더합니다. 사용량 미확인은 NULL을 유지하고 0으로 추정하지 않습니다.

생성 결과 서비스의 기존 Vault/scope → control → 세션 → job 잠금 아래 검사하고, 같은 트랜잭션에 RESPONDED 원장과 통과 초안·전체 근거를 저장합니다. 같은 job의 결과 두 건이 동시에 반영되어도 먼저 commit한 초안이 후속 검사에 보입니다. 품질 판정·원장·문항·근거·commit 실패나 쓰기 후 지식 게이트·날짜·lease 변경은 결과 반영 전체를 rollback하여 호출 전에 commit한 STARTED만 남깁니다. 완료된 시도의 동일 ID 재전송은 기존 요약을 반환하며 이력이 바뀌어도 재판정하지 않습니다. 이미 확정한 원장·초안을 소급 변경하지 않습니다.

정상 응답의 중복은 통신 실패가 아니라 해당 슬롯의 품질 실패입니다. 3.17의 예약 함수가 실패 슬롯에만 새 논리 요청과 다음 품질 회차를 등록합니다. 통신 실패는 기존 요청/입력으로 최대 3회, 정상 품질 실패는 슬롯별 최대 3회 정책을 유지하며 새 ID·재점유로 한도를 초기화하지 않습니다. 통과 슬롯은 다시 호출하지 않습니다. 소진이나 호출 시간 부족은 3.18의 마감으로 이어지고, 현재 근거 차단·확정 초안 불일치·마감 시 중복은 원본을 보존하는 보류로 남깁니다.

새 migration·설정·운영 명령·HTTP 경로는 없습니다. 개발/테스트의 명시적 대역 호출만 사용하며 자동 실행 연결은 3.20을 따르며 실제 LLM·월 비용 예약·Today/제출 API·import 무효화와 브라우저 공개는 후속 범위입니다. 정답의 의미적 정확성과 실제 모델의 품질 승인은 이 중복 검사만으로 검증됐다고 보지 않습니다.

### 3.20 생성·replay 영속 실행기와 앱 수명주기의 구현 계약

4-D-7은 **이미 등록된 due 작업 선택 → 짧은 점유 commit → 연결 밖 호출/계산 → 원자적 저장/게시 → 재시도 예약 또는 마감**을 [learning_worker.py](../../backend/src/personal_learning_app/learning_worker.py)의 `LearningWorker`로 연결합니다. 예를 들어 두 문항 중 하나만 생성된 상태에서 앱이 종료돼도, 다음 기동은 같은 job·입력·성공 문항을 읽고 실패 슬롯의 남은 시도만 이어갑니다. 실행기는 새 일일 세션·생성 job·replay job을 등록하지 않습니다. 사용자 진입으로 작업을 최초 등록하는 Today POST는 후속 API 범위입니다.

#### 실행과 점유

기존 단일 Uvicorn 프로세스의 FastAPI lifespan에서 실행기를 하나 시작합니다. 각 주기 시작에 기존 Database.readiness_code로 현재 migration head와 DB 연결을 검사하며 준비되지 않았으면 점유·반영 없이 5초 뒤 재검사합니다. 한 주기에 replay를 먼저 처리한 뒤 생성/만료를 처리하며 기본 대기는 1초입니다. 중간에 종료 요청이 들어오면 새 처리 단계에 진입하지 않습니다. DB 작업은 독립 Session·명시적 루트 트랜잭션을 사용하는 thread에서 수행하고, 외부 응답·계산·대기 중 DB 연결과 점유 트랜잭션을 유지하지 않습니다.

큐 선택은 7.1의 초기 job-only 제안 대신 **control → 세션(생성/채점) → job** 순서의 `FOR UPDATE SKIP LOCKED`를 사용합니다. 이유는 현재 생성의 세션/job 상태를 원자적으로 함께 바꾸고 기존 ID별 점유 함수를 그대로 재사용하기 위해서입니다. control이 잠겼으면 그 주기는 건너뛰고, 이어서 잠긴 세션/job도 기다리지 않습니다. 점유 트랜잭션에서는 Vault/scope 잠금을 나중에 획득하지 않으며, commit 뒤의 별도 준비·게시에서 기존 지식 → control → 세션/job 순서를 따릅니다. 짧은 전역 점유 직렬화 비용을 허용하는 단일 관리자 앱의 선택이며 다중 사용자 처리량을 보장하지 않습니다.

현재 epoch의 QUEUED/RETRY_WAIT는 저장된 next_run_at 이후, RUNNING은 lease 만료 후에만 선택합니다. 유효한 RUNNING·예산/복구 보류·최종 작업은 일반 실행 대상이 아닙니다. 전역 복구 보류는 두 큐를 모두 막고, projection 재계산 필요/미게시 version은 생성·만료를 막습니다. 복원 준비와 새 FULL이 실행기에 작업을 자동 재개시키지 않습니다.

#### 생성과 replay 연결

- 생성은 기존 계획의 슬롯을 materialize하고 원장 판정·예약 함수를 호출합니다. 최초 요청은 같은 job에 영속 등록하고 RETRY_WAIT로 반납하며, 다음 점유가 그 요청을 호출합니다. 호출 뒤 실패 슬롯의 예약과 전체/부분/0문항 마감을 같은 기존 서비스로 이어갑니다. 통신 재시도 시각·Retry-After·품질 회차·성공 문항·불변 원장을 유지하고, 중단 후 STARTED도 이미 사용한 통신 시도로 셉니다.
- replay는 원래 입력을 읽고 연결을 반환한 뒤 계산하며, 긴 계산에는 15초마다 기존 갱신 함수로 60초 lease를 연장합니다. 게시 시 source version·전체 지식 head·현재 효력·token/lease/epoch를 다시 검사합니다. 입력 변경은 현재 결과를 버리고 같은 job에서 다시 읽으며, 근거 거부는 원본·기존 projection·재계산 필요 표시를 보존합니다.
- 일반 처리 오류는 현재 소유권이 여전히 유효한 경우에만 같은 job을 RETRY_WAIT로 반납하고 `next_run_at=max(기존 시각, DB 현재 시각+5초)`를 저장합니다. 반납도 실패하면 기존 작업/시도와 lease를 보존해 만료 회수로 이어갑니다. DB 장애·예기치 않은 예외는 안전한 코드/예외 종류·프레임만 기록하고 주기를 5초로 늦춥니다. 원본/작업 삭제·자동 FAILED/EMPTY·시도 초기화로 오류를 숨기지 않습니다.
- 전날의 미공개 생성은 클라이언트 유무와 관계없이 기존 expire_generation으로 정리합니다. 예산 보류의 과거 작업도 포함하지만 복구 보류·전역 학습 보류를 우회하지 않으며, 과거 작업을 호출하거나 새 날짜의 작업으로 바꾸지 않습니다.

운영 제공자와 월 예산 예약은 아직 없습니다. 기본 앱은 **무료 replay·만료 정리만 자동 처리**하며 현재 생성 작업은 보존합니다. 개발/테스트에서 `create_app(..., learning_llm=ScriptedLearningLlmClient(...), scripted_generation_allowed=True)`로 명시한 경우에만 대역 생성을 허용합니다. 대역 주입만으로 호출을 허가하지 않으며 환경변수로 가짜 제공자를 자동 조립하지 않습니다. 운영 환경이나 다른 구현체·미설정·잘못된 bool 허가는 호출 전에 거부합니다. 실제 제공자/비용 연결은 5단계에서 같은 준비·시도·결과 경계를 확장합니다.

#### 종료와 검증 경계

종료 시 stop 신호로 새 단계와 다음 주기를 막고 현재 호출/계산·DB 작업을 마친 다음 연결 풀을 dispose합니다. task 취소도 이미 시작된 thread가 끝날 때까지 기다리며, 취소를 외부 호출 미실행으로 추정하지 않습니다. Compose app의 stop_grace_period는 45초입니다. 이 시간을 넘긴 계산이나 프로세스 강제 종료는 원본·STARTED·예약을 보존하고 다음 기동에서 lease 회수 후 이어갑니다. 외부 호출의 정확히 한 번 실행은 보장하지 않습니다.

중간 저장 상태를 검증하는 기존 HTTP 테스트는 `create_app(..., start_worker=False)`로 실행기를 명시적으로 끕니다. 이는 앱 factory의 테스트 제어이며 운영 Compose에 worker 비활성 환경변수를 추가한 것이 아닙니다. 별도 수명주기/DB 통합 테스트는 기본 실행기를 켜서 실제 게시·대기·종료를 확인합니다. 새 스키마·운영 의존성·HTTP 경로·주관식 채점 실행기·복원 재개 CLI는 추가하지 않습니다.

### 3.21 import 의존 문항 무효화와 현재 사용 게이트의 구현 계약

지식의 현재 head가 바뀌면 그 지식을 사용한 문항·응답도 같은 경계에서 효력을 바꿔야 합니다. `finish_import`는 새 FULL과 identity/head를 활성화한 뒤 `invalidate_import_items`를 호출합니다. 이미 읽은 이전/신규 Claim 데이터로 변경·제거된 기존 의존성을 먼저 좁힙니다. 그 Claim을 사용하는 비공개·공개 문항의 **전체 필수 Claim**을 검사하므로 출력이 직접 인용하지 않은 Claim 변경도 빠뜨리지 않습니다. 문항 본문·고정 계획·근거 snapshot·기존 답변과 확정 점수/feedback은 변경하지 않습니다.

| 현재 지식과 고정 입력의 관계 | 문항/학습 처리 |
|---|---|
| Claim 제거·비활성화 또는 개념 제거 | 최초 `CLAIM_INACTIVE` 무효화 |
| 고정한 Claim 내용 hash와 현재 hash가 다름 | 최초 `CLAIM_CONTENT_CHANGED` 무효화 |
| 관측한 미해결 차단 이슈 | 최초 `BLOCKING_ISSUE` 무효화. FULL의 이슈 누락으로 해제하지 않음 |
| 검증이 `UNVERIFIED`, `CONTRADICTED`, `NEEDS_REVIEW`, `OUTDATED`로 변경 | 최초 `VERIFICATION_WITHDRAWN` 무효화 |
| 같은 내용/개념의 새 FULL·정상 검증 revision 갱신·제목 변경 | 과거 입력과 학습 효과 보존, 현재 게이트를 통과하면 같은 문항 사용 |
| scope 비활성화·SYNCING/BLOCKED·단순 `valid_until` 만료 | 새 사용만 보류, 영구 무효화/EXCLUDED 없음 |
| 학습 선언/목표 불일치 또는 검증 자료·문맥의 동일성을 확정할 수 없음 | 사용 보류. 의미 동일성을 LLM으로 추정하거나 과거 학습 효과를 임의 철회하지 않음 |

#### 원자적 반영과 잠금

import는 기존 Vault → scope → 지식 identity 잠금을 유지하고, 새 head와 lease 해제를 READY 상태로 함께 flush합니다. 변경된 기존 Claim이 없으면 학습 이력 조회와 control 잠금을 생략합니다. 대상이 있으면 control → 정렬한 관련 세션 → 생성 job → 채점 job → 문항 → 응답을 잠급니다. 동일 Vault/Claim·고정 내용 hash·학습 단위의 현재 판정은 한 import의 지식 잠금 안에서 재사용합니다. 이 캐시는 영구 무효화 사유 판정에만 사용하고, 제출/조회에서는 시간에 따라 달라지는 현재 사용 가능성을 새로 확인합니다. 같은 트랜잭션에서 최초 무효화 시각/사유를 저장하고, 답변이 있으면 기존 `record_invalidated_outcome`으로 EXCLUDED 이벤트·source version 증가·replay 필요를 등록합니다. 여러 답변은 각각 제외하지만 기존 미완료 replay 작업 하나를 재사용합니다. 이미 RUNNING인 replay의 target/token/예약을 덮어쓰지 않습니다.

이미 GRADED인 결과는 그대로 보존합니다. 아직 결과가 없는 답변만 점수 NULL의 INVALIDATED 결과를 만들고 진행 중 채점의 token/lease를 해제해 CANCELLED로 종료합니다. 이후 도착한 이전 채점 결과는 채택하지 않습니다. 전역 복원 보류 중에도 새 FULL의 지식 효력 변경은 반영할 수 있지만 replay는 BLOCKED_BY_RECOVERY로 남고 복원 보류를 해제하지 않습니다.

처리 후 **처음 확보한 import lease의 만료 시각**을 DB 시각과 다시 비교합니다. API는 최종 인증과 commit 직전 만료도 재검사합니다. 문항·이벤트·replay 저장, lease, 최종 인증 또는 commit 중 하나라도 실패하면 새 head와 모든 효력 변경이 함께 rollback합니다. NOOP에는 이 처리를 다시 실행하지 않습니다. 뒤의 정상 검증 회복도 최초 무효화·제외 이벤트를 되돌리지 않습니다. import 안에서 장시간 학습 계산이나 LLM 호출을 실행하지 않습니다.

#### 자정 판정과 안전한 사용

`quiz_progress.abandoned_at_deadline`은 4.3의 불변 시각으로 자정 당시 필수 문항과 마감 전 수락 답변을 비교하는 읽기 전용 함수입니다. 관련 문항을 새로 무효화하기 전에 같은 잠금 안에서 DB 시각을 읽고 `close_abandoned_session`으로 전날 미제출을 ABANDONED·`closed_at=deadline_at`·`DATE_EXPIRED`로 저장합니다. 무효화 시각은 이 DB 시각으로 한 번만 기록합니다. 자정과 같은 시각의 무효화는 자정 당시 필수 집합에 포함하며 이미 ABANDONED인 세션은 바꾸지 않습니다. 모든 유효 문항을 제출한 세션의 채점/현재 완료 집계는 이후 제출·결과 연결에서 이 판정을 재사용합니다.

`quiz_knowledge.item_knowledge_use`는 쓰기 없이 전체 고정 의존성과 현재 게이트·내용 hash·개념 문맥을 비교합니다. 조회 호출자는 **REPEATABLE READ 읽기 snapshot**으로 여러 조회의 일관성을 보장해야 합니다. 쓰기 호출자는 지식 잠금을 control보다 먼저 획득합니다. MCQ/주관식/답변 저장 진입점은 이 순서를 적용하고 새 답변 저장 전후 현재 게이트를 검사합니다. 일시 차단 동안 수락하지 않으며 조건 회복 시 동일 문항을 계속 사용합니다. 같은 제출 키의 재전송은 이미 저장한 원본을 재사용하고 새 효과를 만들지 않습니다. 전역 복원 보류는 기존대로 새 제출을 막습니다.

import POST와 이력 GET의 `follow_up_status=LEARNING_REPLAY_PENDING`은 지식 반영과 학습 projection의 현재 계산 대기를 구분합니다. 단일 사용자 전역 source/published version 또는 rebuild 필요를 기준으로 하므로 해당 import만의 고정 완료 이력이 아닙니다. 계산 대기가 없으면 `NOT_REQUIRED`입니다. 이력 조회는 작업을 등록하거나 상태를 변경하지 않습니다.

4-E-1 자체는 새 schema·운영 설정·명령·퀴즈 HTTP 경로를 추가하지 않았습니다. 공개 조회와 미생성 고정 슬롯의 영구 불가/EMPTY 마감은 3.22에서 연결하며, 제출/결과 API는 3.23에서 같은 게이트와 자정 판정으로 연결했습니다. 무효화된 정답/해설을 정상 지식처럼 노출하지 않습니다. 현재 생성의 근거·무효 초안 검사는 공개를 계속 차단하고 새 출제를 자동 등록하지 않습니다.

### 3.22 후보/Recipe 선정과 Today/공개 문항 API의 구현 계약

4-D-8은 검증된 현재 지식과 게시된 학습 상태를 하루 계획으로 고정하고, 관리자가 조회와 명시적 생성 명령을 분리해 사용할 수 있도록 연결합니다. 흐름은 **읽기 전용 준비 조회 → 빈 JSON 생성 POST → 기존 영속 실행기 → 한 번의 공개 → 안전한 질문 조회**입니다. 브라우저 화면·답변/결과 API·주관식 채점 실행과 실제 provider/월 비용 예약은 이 범위에 포함하지 않습니다. 관련 작업은 [Issue #84](https://github.com/maeng0830/personal-learning-app/issues/84)입니다.

#### 후보와 불변 선정 입력

`quiz_selection.select_generation_plan`은 현재 scope head의 활성 개념·학습 목표별로 모든 활성 핵심 Claim의 기존 출제 게이트를 확인합니다. 핵심 Claim이 없거나 8개를 초과하면 해당 단위를 제외하며 일부만 잘라 제공하지 않습니다. 단위/Recipe identity 등록 없이 현재 게시 projection과 과거 공개 시각만 읽습니다.

- 우선순위는 due → NEW → 보충입니다. 같은 bucket에서 due의 예정 시각, 고확신 오답 위험의 내림차순, theta의 오름차순, importance의 내림차순, 마지막 공개 시각의 오름차순으로 비교합니다. 이어 이미 선정한 개념/목표/domain과의 중복 수가 적은 후보를 우선하고 `(vault_id, concept_id, objective)`로 결정합니다. 공개 이력이 없으면 가장 오래된 후보로 취급합니다.
- 학습 상태가 없으면 NEW입니다. 보충만 마지막 공개 후 24시간을 검사하고 정확히 24시간부터 허용합니다. NEW/due는 예외이며 비공개 초안은 노출로 세지 않습니다. 공개 뒤 무효화된 문항의 노출은 남습니다.
- 슬롯 Q1~Q3는 MCQ, Q4는 SUBJECTIVE입니다. 각각 REVIEW/STANDARD/CHALLENGE/SUBJECTIVE의 고정 gap을 쓰며 서로 다른 단위를 최대 4개 선정합니다. 후보가 부족하면 Q1부터 순서대로 채우고 나머지 슬롯을 생략하며 형식을 바꾸지 않습니다.
- 각 형식·목표의 16개 깊이/맥락 Recipe 중 기존 계산 함수의 보정 난도가 목표에 가장 가까운 것을 고릅니다. 거리는 v1의 소수 12자리로 비교하고 동률은 깊이→맥락 순서입니다.

새 계획 JSON의 `selection`에 `daily-selection-v1`, source version, 후보별 bucket·제외 사유·theta·위험·중요도·복습/노출 시각, 선택 슬롯/Recipe/목표·보정값과 읽은 전체 Recipe 보정 입력을 저장합니다. 선택 슬롯은 전체 고정 Claim snapshot과 당시 계산 파라미터를 보존합니다. 선택/후보·슬롯의 불일치와 전체 1 MiB 초과를 거부합니다. 기존 schema 1 계획에서 `selection`이 없는 경우는 허용하고 과거 계획을 다시 선정하거나 덮어쓰지 않습니다. 새 DB migration은 없습니다.

#### HTTP·권한·읽기 계약

세 경로는 모두 `/api/v1` 아래의 관리자 쿠키 세션 전용입니다. Authorization/import 토큰은 거부합니다. POST는 기존 4 KiB 제한·중복 키 거부 JSON 파서와 Origin/CSRF 보호를 재사용하며 본문은 `{}`만 받습니다. 클라이언트 날짜·모델·Claim·예산 입력은 받지 않습니다. 모든 응답은 `Cache-Control: no-store`입니다.

| 경로 | 현재 반환/처리 |
|---|---|
| `GET /quiz/today` | DB 시각의 서울 날짜, `session` 또는 null, job ID/상태 또는 null, `generation_action`, `reason`, source/published version·pending/recovery 상태 |
| `POST /quiz/today/generate` | 신규/추가 생성 재개/기존 실행은 202와 같은 Today DTO, 공개/종료 및 추가 호출 없는 원장 마감은 200. 새 등록 불가/재개 불가 조건은 409 사유, 내부 상태 불일치는 503의 비공개 오류 코드 |
| `GET /quiz/sessions/{id}` | 세션 요약과 공개 질문 배열. 미공개는 `items=[]`; 알 수 없는 ID는 404, UUID 형식 오류는 422 |

GET은 REPEATABLE READ의 일관된 업무 snapshot과 인증 행의 공유 잠금을 사용합니다. 세션·job·학습 identity 생성, 지난 날짜 종료, lease 회수, 호출·비용 예약을 하지 않습니다. DB 시각과 저장된 문항/답변/결과로 진행 상태만 계산합니다. 자정 당시 미제출은 기존 `abandoned_at_deadline`을 먼저 적용하며 무효화로 뒤집지 않습니다. 이때 실제 공개된 VALIDATED 슬롯만 필수 집합에 포함합니다. 부분 공개에서 EXCLUDED로 남긴 비공개 완성 초안은 무효화 시각이 없더라도 필수 집합에 넣지 않습니다. 전체 유효 문항 0개, 미제출, 채점 대기, 최종 미채점, 완료를 구분하고 일시 차단을 완료로 간주하지 않습니다.

질문 DTO는 item ID/version·슬롯·형식·수락 답변 유무·availability/사유·질문과 MCQ의 `choice_id/text`만 명시적으로 담습니다. 정답·해설·rubric·예시 정답·Claim 원문·계획/프롬프트·실행 token을 직렬화하지 않습니다. 영구 무효는 INVALIDATED, 일시 게이트 실패는 PAUSED_BY_KNOWLEDGE이며 질문은 null, 선택지는 제외합니다. 이미 제출한 문항에도 같은 보수적 공개 규칙을 적용합니다. 결과 전용 API는 3.23에서 별도 DTO로 연결했습니다.

#### 생성·재개와 종료

POST는 인증 → 정렬된 지식 잠금 → control → 세션/job 순서를 적용합니다. 신규 생성은 최신 projection과 현재 후보·실행 허가를 요구하고 같은 날짜 UNIQUE로 세션/job을 한 번만 등록합니다. job 없는 PLANNED/PENDING 세션은 동일 ID에 job을 등록할 수 있습니다. 실제 슬롯/identity·요청/호출은 기존 실행기가 나중에 만듭니다. 이미 대기/실행/공개/종료한 작업의 ID·계획·원장을 교체하지 않습니다.

예산 차단은 동일 고정 입력의 현재 지식·남은 시도·호출 시간 여유·설정/허가를 확인한 뒤 재개합니다. 복원 차단은 추가로 현재 epoch의 로컬 승인과 전역 보류 해제가 필요합니다. 기존 요청·횟수·next_run_at을 유지하고 QUEUED로 돌릴 뿐 backoff를 당기거나 새 계획으로 바꾸지 않습니다. 로컬 승인 CLI는 4-G-1에서 연결했으며 복원 계약을 따릅니다. GET이 반환한 START/RESUME는 예약이나 호출 권한이 아닙니다.

원장의 COMPLETE는 모든 초안의 완성과 모든 시도의 소진을 모두 포함하므로 일괄 GENERATION_EXHAUSTED로 재개를 거부하지 않습니다. 추가 호출이 없는 보류 작업은 현재 epoch/승인·projection·날짜·고정 근거를 확인한 뒤 GET에서 RESUME를 안내하고 실제 POST에서 같은 job을 READY/PARTIAL 또는 FAILED로 마감합니다. 현재 client/비용 허가·호출 시간 여유는 요구하지 않고, 새 점유·요청·시도·비용 예약 없이 기존 snapshot·횟수·next_run_at을 보존합니다. 남은 호출이 있는 경우에는 기존 설정/허가·시간 여유·재시도 조건을 그대로 적용합니다.

생성 도중 고정 근거 중 일부라도 영구 무효화되면 POST 또는 현재 점유 실행기가 같은 잠금 경계에서 남은 생성을 멈춥니다. VALIDATED이며 현재 모든 근거가 안전한 완성 문항만 기존 원장·snapshot·형식/난도·30일 중복 검사를 거쳐 PARTIAL로 공개합니다. 나머지 슬롯은 EXCLUDED로 닫습니다. 안전한 완성 문항이 없으면 EMPTY/NO_VALID_ITEMS와 CANCELLED로 종료합니다. 원래 전체 계획·요청·횟수는 그대로이며 새 배치/추가 호출/당일 보충은 없습니다. RUNNING의 token/lease를 해제하므로 늦은 결과는 거부됩니다. 일시 차단·단순 만료만으로는 이 종료를 하지 않습니다. 전역 복원 보류 또는 승인 없는 복원 job도 자동 종료/재개하지 않습니다.

신규/재개 POST에서만 지난 공개 세션의 자정 미제출과 과거 미완료 생성 종료를 기록합니다. 등록·재개·부분/EMPTY 종료 후 최종 인증과 날짜를 확인하고, 새 계획/부분 공개의 현재 근거도 commit 직전에 재검사합니다. 실패하면 이전 날짜 종료와 새 등록을 포함한 같은 트랜잭션 전체를 되돌립니다.

운영 환경은 실제 provider/비용 구현 전까지 NOT_CONFIGURED입니다. 개발/테스트에서 명시적으로 주입한 `ScriptedLearningLlmClient`와 `scripted_generation_allowed=True`만 실행을 허용합니다. 환경변수·DB 자동 seed·운영 fallback을 추가하지 않습니다. POST 자체는 LLM을 호출하지 않으며 기동/폴링도 새 작업을 만들지 않습니다.

### 3.23 답변 API와 주관식 채점 실행의 구현 계약

4-E-2는 **공개 문항 → 답변 원본 우선 저장 → 객관식 즉시 판정/주관식 영속 실행 → 결과 조회 → 기존 replay 게시**를 연결합니다. [Issue #86](https://github.com/maeng0830/personal-learning-app/issues/86)의 범위이며, 학습 계산식·접수 순서·import 무효화 계약을 다시 구현하지 않습니다. 화면과 학습 이력/현황 조회는 4-F, 복원 계획·명시적 재개는 4-G-1, 실제 제공자와 비용 예약/정산은 5단계입니다.

#### 제출과 결과 공개

모든 경로는 관리자 쿠키 세션 전용이며 Bearer/import 인증을 거부합니다. POST는 Origin/CSRF를 확인합니다. 답변만 UTF-8 JSON 본문을 최대 **24 KiB**까지 허용하여 한국어 주관식 최대 4,000자를 저장할 수 있게 합니다. 인증·지식·Today 요청의 기존 4 KiB 상한은 유지합니다. 상한은 내부 인자로 전달하며 요청의 query parameter로 변경할 수 없습니다. 중복 JSON 키·알 수 없는 필드·잘못된 UUID/버전/형식/확신도/정답 선택지를 거부합니다. 답변 입력의 길이·정규화 규칙은 기존 3.6을 따릅니다.

| 경로 | 처리와 반환 |
|---|---|
| `POST /quiz/items/{item_id}/answers` | `submission_key`, `question_version`, `answer`, `confidence`를 받습니다. 최초 201, 같은 입력 재전송 200이며 `response_id`, `submission_status=SAVED`, `grading_status`, `learning_status`를 반환합니다. |
| `GET /quiz/items/{item_id}/result` | 수락 답변·확신도·접수 시각·현재 사용 가능 여부·채점/학습 상태와 확정 결과를 반환합니다. 미제출은 409 RESULT_NOT_AVAILABLE, 비공개/알 수 없는 문항은 404입니다. |
| `GET /quiz/sessions/{session_id}/result` | 공개/유효/제출/채점 대기/최종 미채점/채점 완료 수·진행 상태와 총점/분모, 학습 갱신/복원 대기를 반환합니다. 채점 완료된 유효 문항만 합산하며 하나도 없으면 총점과 분모 모두 NULL입니다. |

제출은 인증 → Vault/scope → control → 세션/item 순서로 기존 저장 함수를 호출합니다. 객관식은 답변·결과·학습 이벤트/replay 필요와 진행 상태를, 주관식은 답변·당시 입력/접수 순번·고정 채점 계획/job과 진행 상태를 한 트랜잭션으로 저장합니다. HTTP 요청 안에서 LLM을 호출하지 않습니다. commit 직전에 인증·당일 기한·공개/무효화·현재 지식 게이트를 다시 확인하고 실패하면 모두 rollback합니다. 마지막 답변이 세션을 완료 상태로 바꾸더라도 자신의 상태 변경 때문에 수락을 거부하지 않습니다.

동일 `submission_key`와 동일 입력은 날짜 변경·후속 무효화 뒤에도 원래 수락을 반환합니다. 현재 인증/CSRF는 계속 필요합니다. 같은 키의 다른 입력은 409 SUBMISSION_CONFLICT, 다른 키의 이미 제출한 문항은 409 ALREADY_ANSWERED입니다. 순번·결과·job·학습 기여를 추가하지 않고 기존 원본을 보존합니다.

결과 GET은 Today와 같은 REPEATABLE READ·최종 인증·no-store를 사용하고 DB를 변경하지 않습니다. 미채점 대기 중에는 정답·rubric·해설을 공개하지 않습니다. 확정 결과에는 원래 답변 입력의 정답/해설·rubric과 검증된 항목별 판정/Claim만 명시적으로 구성합니다. 계획·프롬프트·전체 내부 snapshot·실행 token·호출 원장 자체를 직렬화하지 않습니다. 영구 무효 문항은 자신의 답변만 보존해 보여 주고 점수·정답·해설·rubric·근거를 숨깁니다. 일시 차단/만료는 PAUSED_BY_KNOWLEDGE를 표시하되 이미 수락한 답변의 원래 결과를 바꾸지 않습니다.

#### 채점 호출 원장과 실행 경계

`0016_grading_attempts`는 빈 `grading_attempts` 테이블과 불변 이력 trigger만 추가합니다. 기존 채점 계획·답변·결과를 변경하거나 시도를 자동 생성하지 않습니다. 각 행은 job FK, 고정 request ID와 canonical JSON SHA-256, 시도 번호 1~3, 실행 token/복원 epoch, 시작/완료 시각, 검증된 결과 또는 안전한 오류 코드, 재시도 최소 시각/Retry-After를 저장합니다. `(job_id, attempt_no)`는 UNIQUE입니다. STARTED에서 RESPONDED/FAILED로 한 번만 전환하며 identity 변경·완료 결과 변경·삭제를 DB에서도 거부합니다. 응답 유실·복원으로 STARTED가 남아도 소비한 시도로 셉니다.

기존 실행기는 readiness와 전역 복구 보류를 확인한 뒤 due 채점을 control → 세션 → job의 SKIP LOCKED로 점유합니다. 이미 수락한 답변은 날짜가 바뀌거나 projection이 dirty여도 채점할 수 있습니다. lease는 **60초**이며, 준비/결과 저장은 별도 트랜잭션에서 Vault/scope → control → 세션 → job → item/response를 잠급니다. 고정 입력·request hash·현재 owner/epoch·기한과 영구 무효화를 검사합니다. 일시적인 scope 차단·근거 만료로 고정 입력을 바꾸거나 수락 답변을 취소하지 않습니다.

개발/테스트의 명시적 대역·실행 허가만 호출할 수 있으며 운영 미설정을 우회하지 않습니다. 호출 timeout 30초와 commit 여유 15초를 사용하고 준비 시 남은 lease가 45초보다 짧으면 현재 owner의 lease를 갱신합니다. STARTED를 commit하고 DB 연결/잠금을 반환한 뒤 한 번 호출합니다. 결과 저장 시 owner/epoch·lease·현재 영구 유효성을 다시 확인합니다. 결과·원장 완료·job 종료·학습 이벤트/replay 등록·세션 진행 갱신과 최종 lease 검사는 한 트랜잭션입니다. 늦은 이전 owner의 결과는 반영하지 않고 원본/시도는 보존합니다. 종료 중에도 기존 thread/호출 정리 규칙을 따릅니다.

#### 오류·재시작·진행 상태

형식/점수 규칙 오류는 **즉시 최종 FAILED·score NULL**로 마감합니다. INVALID_OUTPUT/OUTPUT_TOO_LARGE에 새 품질 회차나 자동 재채점을 적용하지 않습니다. TIMEOUT/TRANSIENT_ERROR/RATE_LIMITED만 최초 포함 최대 **3회**이며, 완료 DB 시각+2초/4초+0~1초 jitter와 Retry-After 중 늦은 시각을 원장/job에 저장합니다. 새 worker도 같은 요청/입력·시도 수·예약 시각을 따릅니다. 세 번째 통신 오류는 ATTEMPTS_EXHAUSTED·NULL입니다.

유실된 STARTED의 회수는 이전 호출을 미실행으로 지우지 않습니다. 만료 lease/명시적 반납 뒤 같은 계획의 다음 시도로 진행하며, STARTED 3개면 네 번째 호출 없이 최종 미채점으로 닫습니다. 이미 RESPONDED/영구 실패인 원장과 결과가 불일치하면 덮어쓰지 않고 보류합니다. 예상하지 못한 예외/commit 실패는 결과 트랜잭션을 rollback하고 기존 시도를 보존한 채 최소 5초 뒤 재검사합니다. 일반 통신 backoff도 앞당기지 않습니다.

대역 미설정은 NOT_CONFIGURED·FAILED, 명시적 비용 허가 부족은 SKIPPED_BUDGET/job CANCELLED·NULL이며 호출/STARTED를 만들지 않습니다. UNCERTAIN도 NULL·학습 미반영입니다. 모든 최종 미채점은 재기동·월 변경·조회로 자동 재등록하지 않습니다. 실제 제공자의 usage/미확정 과금 정산은 5단계에서 이 원장과 함께 연결합니다.

공개/유효 문항과 수락 답변·최종 결과로 진행 집계를 재사용합니다. 제출 후 IN_PROGRESS/WAITING_FOR_GRADING, 전부 확정되면 COMPLETED 또는 COMPLETED_WITH_UNGRADED를 같은 쓰기 트랜잭션에 저장합니다. 자정에 미제출이 있던 ABANDONED는 지연 채점으로 완료로 뒤집지 않습니다. GRADED만 기존 학습 이벤트를 등록하고 replay는 원래 접수 순서/당시 입력으로 게시합니다. 결과의 PENDING_GRADING·PENDING·APPLIED·NOT_APPLICABLE·EXCLUDED·RECOVERY_REQUIRED는 답변 저장·채점·학습 반영이 서로 다른 단계임을 나타냅니다.

복원 준비는 진행 중 채점 job만 보류하고 모든 원장·당시 token/epoch·횟수·입력을 보존합니다. 최신 FULL만으로 채점을 재개하지 않으며 4-G-1의 명시적 검사/재개를 기다립니다. 최종 결과나 영구 무효화된 문항의 채점은 부활시키지 않습니다.

### 3.24 Today·풀이·결과 화면의 구현 계약

4-F-1은 **로그인 확인 → 실제 Today 진입 → 필요한 생성 명령 → 공개 문제 풀이/확신도 → 답변 저장 → 채점/학습 반영 → 결과 조회**를 React와 기존 API로 연결합니다([Issue #88](https://github.com/maeng0830/personal-learning-app/issues/88)). 4-F-2의 이력·학습 현황 조회/화면은 별도 흐름이며 이번에 제공하지 않습니다. 실제 모델·비용·대역 활성화 설정·복원 재개를 화면에서 우회하지 않습니다.

#### 경로와 실제 진입

로그인 후 `/`·`/login`은 Today로 해석합니다. `/today`, `/quiz/{session_id}`, `/quiz/{session_id}/result`를 직접 열거나 새로고침할 수 있으며, 백엔드는 이 경로의 HTML shell만 제공합니다. UUID 형식의 문제 경로만 등록하고 미구현 경로·잘못된 API/asset 경로까지 HTML로 돌리는 catch-all은 추가하지 않습니다. 링크의 기본 href, 브라우저 뒤/앞 이동과 새 탭 열기를 유지하며 내부 이동에서는 제목에 포커스를 옮깁니다.

최초 인증 후의 실제 Today 진입, Today 링크·오늘 다시 열기 클릭, 브라우저의 해당 경로 직접 열기/새로고침/뒤로 이동을 한 번의 진입으로 취급합니다. 같은 진입은 최초 GET/필요 POST의 promise를 공유하므로 StrictMode effect 재실행·인증 재확인·로딩 해제는 생성 POST를 반복하지 않습니다. GET이 끝나기 전에 화면을 떠나면 생성 POST를 보내지 않습니다. 처음에 숨겨진 화면도 읽기만 하며 이후 포커스만으로 생성하지 않습니다. 가시성은 최초 진입에서 고정하므로 GET 대기 중 탭이 표시돼도 생성으로 승격하지 않습니다. 실제 화면 이탈/인증 중단 뒤에는 같은 미완료 GET에 다시 연결해도 생성 의도를 되살리지 않습니다. StrictMode의 같은 작업 안 cleanup/remount만 중복 요청 없이 공유합니다. 최초 준비가 끝나기 전에는 오늘 다시 열기를 잠시 비활성화합니다.

준비 GET의 START/RESUME에서만 같은 진입의 POST를 한 번 실행합니다. HTTP 응답이 유실돼도 같은 진입에서 생성 POST를 자동 재전송하지 않습니다. 3초 간격의 표시 중인 화면 폴링·focus/visibility·상태 다시 확인·DB 연결 복구는 GET만 수행합니다. GET의 상태가 START/RESUME로 바뀌어도 그대로 POST하지 않으며 실제 Today 재진입으로 현재 서버 조건을 다시 판단합니다. 날짜 변경도 같은 규칙이며 과거 풀이 화면의 조회로 오늘 생성하지 않습니다.

#### 답변과 불확실한 수락

객관식 선택지 또는 최대 4,000 코드 포인트의 주관식과 확신도 1~4를 받습니다. 확신도는 자신의 답이 맞다고 생각하는 정도이며 점수와 별개라는 설명을 함께 표시합니다. 제출 전 정답·rubric·예시 정답·해설을 요청하거나 화면에 넣지 않습니다.

최초 제출에서 UUID 키와 정규화 답변/확신도/version을 메모리에 고정하고 저장 중 중복 클릭을 막습니다. 응답이 끊기면 입력을 고정한 채 결과 GET으로 수락 여부를 확인합니다. 사용자가 재전송하면 같은 키·payload를 사용합니다. 다른 탭이 먼저 수락한 경우에도 서버에 저장된 답변을 읽어 보여 주며 새 입력으로 결과를 덮어쓰지 않습니다. 새로고침/재접속은 공개 문항의 수락 여부부터 읽고 이미 수락한 문항에 제출 폼을 다시 열지 않습니다. 원본은 서버에 저장되며 미수락 초안·제출 키·인증은 localStorage/sessionStorage에 저장하지 않습니다.

입력과 불확실한 제출은 같은 화면의 일시적인 인증/DB 연결 확인 중 메모리에 유지하되 화면을 숨기고 조회/입력을 중지합니다. 복구는 GET으로만 확인합니다. 로그아웃·인증 만료·비밀번호 재설정으로 인증이 해제되면 개인 화면과 메모리 답안을 제거합니다. 로그인/로그아웃/만료가 확정되면 진행 중 인증 조회도 취소하여 늦은 이전 인증 응답이 개인 화면을 다시 열지 못하게 합니다. 다른 탭의 재로그인 등으로 인증 세션이 교체돼도 이전 화면과 초안을 제거합니다. 화면 종료 뒤 도착한 제출 성공/오류는 새 화면·로그인 상태를 변경하지 않으며, 수락된 서버 답변·채점 작업은 취소하지 않습니다.

#### 표시·현재 유효성·접근성

새 출제 계획은 `quiz-generation-v2`를 사용합니다. 판단에 필요한 조건과 적용 범위를 남기고, 여러 가지를 묻는 경우에는 조건과 질문을 빈 줄로 나눈 뒤 답할 항목을 한 줄씩 번호로 구분합니다. 해설은 주어진 조건에서 정답이 되는 이유를 설명합니다. 비교나 예시는 근거가 있고 이해에 도움이 될 때만 사용합니다. 기존 계획의 재시도는 저장된 버전으로 요청을 재현하며 이미 공개한 문항과 채점 기준은 변경하지 않습니다.

화면은 질문의 줄바꿈을 유지하고 백틱으로 표시한 기술 용어와 별도 줄로 감싼 코드 블록을 구분합니다. HTML이나 링크는 실행하지 않습니다. 객관식은 보기 순서에 따라 A~D를 표시하고 제출과 채점에는 기존 `choice_id`를 사용합니다. 결과 API는 제출 당시 선택한 순번(`answer_choice_number`, 1~4)과 공개 가능한 정답의 순번(`correct_choice_number`)을 제공합니다. 화면은 공개된 보기와 ID를 대조해 내용을 함께 표시합니다. 보기 공개가 중단되면 순번에 해당하는 글자만 표시하며, 영구 무효일 때는 자신이 선택한 글자만 남깁니다.

풀이/결과 화면은 저장·채점·학습 반영 상태를 구분합니다. 대기는 점수 대기로, UNCERTAIN/FAILED/SKIPPED_BUDGET는 최종 미채점으로 표시합니다. 객관식 정답, 주관식 기준별 점수/feedback·예시 답변, 설명과 원래 Claim의 적용 기술·버전/상황을 제출 뒤에 보여 줍니다. 채점이 지적한 부분은 재확인 제안으로 표시하며 사실 검증 완료를 뜻하지 않습니다.

문항 목록과 문항 결과 중 어느 응답에서든 영구 무효화를 확인하면 문제·정답·해설·점수·근거를 숨깁니다. 독립 GET의 늦은 이전 결과가 AVAILABLE이어도 목록에서 확인한 무효화를 뒤집지 않습니다. 개별 결과에서 먼저 확인한 무효화도 해당 화면에서 기억하며, 목록이 이를 반영하고 목록/요약의 진행·공개·유효·수락·채점 대기·최종 미채점 집계가 일치할 때만 점수 합계를 표시합니다. 갱신 전에는 최신 결과 확인 중으로 표시합니다. 서버가 저장한 원본·점수를 수정하거나 클라이언트에서 현재 효력을 새로 승인하지 않습니다.

부분 출제는 준비된 문제만, 후보가 없거나 유효 문항이 없는 경우는 풀 문제 없음으로 표시합니다. 생성 실패와 최종 미채점을 구분하고 분모가 없으면 0점으로 바꾸지 않습니다. 전날 종료·일시 차단·복원 보류에서는 새 제출을 막고 수락 답변의 상태를 조회합니다. 무효 문항 대체·추가 출제·수동 재채점 버튼은 없습니다.

radio/fieldset/legend·명시적인 label과 키보드 이동, 로딩/저장/오류 상태 안내, 텍스트 기반 판정과 모바일 폭을 검증합니다. React 기본 텍스트 렌더링을 사용하며 답변/LLM 출력을 HTML로 삽입하지 않습니다. GET은 10초 timeout·이전 요청 취소/늦은 응답 무시와 보이는 화면의 직렬 폴링을 사용합니다. 운영 의존성과 새 DB migration은 없습니다. Node 기본 테스트 도구를 프론트엔드 빌드 단계에 연결하고 실제 Chromium 검증은 기존 격리 PostgreSQL/앱 fixture를 재사용합니다.

### 3.25 이력·게시된 학습 현황의 구현 계약

4-F-2는 **읽기 전용 이력/학습 현황 → 이전 풀이·결과 또는 게시된 계산의 확인**을 연결합니다([Issue #90](https://github.com/maeng0830/personal-learning-app/issues/90)). 학습 계산식·출제 순서·지식 승인 정책은 바꾸지 않습니다. `/history`와 `/learning`을 직접 열거나 새로고침하고 상단 메뉴로 이동할 수 있습니다. 이 화면의 조회·포커스·폴링·재연결은 세션/identity/job을 만들거나 LLM을 호출하지 않습니다. 새 문제 준비는 기존 실제 Today 진입 계약을 따릅니다.

#### 조회·페이지·인증

두 API는 관리자 쿠키만 허용하고 Authorization 헤더를 거부합니다. 업무 읽기는 `REPEATABLE READ`의 한 snapshot과 DB 시각을 사용하며 시작과 응답 직전에 인증을 검사합니다. 모든 응답은 기존 `no-store` 정책을 따릅니다. 조회는 날짜 종료·세션 정리·학습 재계산·복원 재개도 기록하지 않습니다.

`GET /api/v1/quiz/history`는 기본 20개, 최대 100개를 반환합니다. `limit`는 1~100의 정규 십진 문자열이고 `cursor`는 `2026-12-09_00000000-0000-0000-0000-000000000001`처럼 날짜와 소문자 표준 UUID를 `_`로 연결합니다. 날짜/UUID 내림차순의 마지막 key보다 작은 세션을 읽으며 `limit+1`로 다음 페이지 유무를 확인합니다. 중복/알 수 없는 query key·빈/비정규 cursor는 422로 거부합니다. cursor는 페이지 위치이고 인증 수단이 아닙니다.

응답은 `items`와 nullable `next_cursor`입니다. 각 항목은 기존 세션 요약과 공개/유효/수락/채점 대기/최종 미채점 수이며 질문·정답·답변 원본을 포함하지 않습니다. 진행 상태는 기존 공개 세션/자정 판정으로 읽기만 합니다. 미공개·실패·0문항 이력도 보존하며 공개된 세션만 풀이/결과 링크를 제공합니다. 페이지 위치를 URL query에 보존하여 새로고침·뒤/앞 이동·새 탭이 같은 위치를 읽습니다. 최신 이력으로 돌아가는 링크와 오류 재조회도 GET만 수행합니다.

#### 게시 결과와 현재 지식

`GET /api/v1/learning/summary`는 query를 받지 않습니다. 응답은 `as_of`, 입력/게시 version, `pending`, `recovery_required`, `projection_available`, `counts`와 네 미리보기 목록입니다. version과 단위별 유효 응답 수는 BIGINT 정밀도를 잃지 않도록 십진 문자열입니다.

숙련도·복습 시각·위험 수는 게시된 `learning_unit_states`를 사용합니다. 계산 대기 중에는 이전 게시 결과임을 표시하고 복원 보류도 따로 안내합니다. 조회한 상태 행이 게시 version과 다르거나 version 0에 상태 행이 있으면 미게시 값을 노출하지 않고 `projection_available=false`, `counts=null`, 빈 목록을 반환합니다. 빈 version 0은 정상적인 평가 전 상태입니다. 조회 자체로 게시 여부를 승인하거나 복원 값을 최신으로 확정하지 않습니다.

현재 후보의 지식·학습 목표·전체 핵심 Claim 게이트는 출제 선정과 공유하는 읽기 함수를 재사용합니다. NEW는 현재 지식 조건을 통과하지만 게시된 유효 평가가 없는 단위이고, due는 같은 조건을 통과하며 `next_review_at <= as_of`인 단위입니다. 아직 DB identity가 없는 단위도 NEW로 셀 수 있지만 조회에서 등록하지 않습니다. 실제 생성에는 설정·예산·최신 계산·복원 조건과 기존 노출 제한이 추가로 적용됩니다.

`counts.studied`는 게시된 평가 단위 전체, `new`/`due`는 위 현재 출제 조건을 통과한 수, `misconception`은 최근 고확신 오답이 하나 이상인 게시 단위 수입니다. `blocked_studied`는 현재 후보에 없거나 출제 사유가 있는 평가 단위 수이며 최근 노출 보류도 포함합니다. 현재 범위에서 빠지거나 일시 차단된 단위의 과거 계산을 삭제하지 않습니다. 단위 제목은 현재 개념 metadata를 사용하고 없으면 안정 concept ID로 표시합니다. 현재 출제 허가와 과거 학습 값의 보존은 별개입니다.

목록은 각 최대 10개이며 counts는 전체를 셉니다. `new_units`는 안정 Vault/concept/objective 순서, `due_units`는 오래된 예정 시각과 안정 key 순서입니다. `weakest_units`는 게시된 단위 전체의 theta 오름차순이고 새로운 취약 판정 임계값·백분율·등급은 도입하지 않습니다. `misconception_units`는 기존 최근 5개 유효 답변의 0점·확신도 3~4 횟수 내림차순, theta와 안정 key 순서이며 사실 검증 완료를 의미하지 않습니다.

#### 화면·검증 경계

네트워크 오류/인증 해제·게시 불일치·빈 이력/계산·재계산/복원 대기를 구분합니다. 기존 요청 취소·늦은 응답 무시·현재 인증 세션별 화면 수명과 React 텍스트 렌더링을 재사용합니다. 긴 개념 제목·모바일 폭·키보드 링크 이동·제목 포커스를 확인합니다. 새 migration·설정·운영 의존성은 없습니다. API/실제 Chromium 검증은 격리 PostgreSQL과 명시적 대역만 사용하고 실제 Vault·유료 모델 품질·운영 배포 완료를 뜻하지 않습니다.

### 3.26 로컬 복원 작업 재개의 구현 계약

복원 후 과거 답변과 호출 원장을 보존하면서 안전한 작업만 재개하기 위해 기존 recovery CLI를 확장했습니다([Issue #92](https://github.com/maeng0830/personal-learning-app/issues/92)). HTTP 복구 API·새 서비스·LLM 호출 옵션은 추가하지 않습니다. `resume-jobs --dry-run`은 REPEATABLE READ와 DB의 READ ONLY 트랜잭션에서 계획을 만들고, 쓰기 명령은 계획을 표시한 뒤 TTY에서 `RESUME` 확인을 받습니다. 확인 중에는 DB 연결/잠금을 유지하지 않습니다.

적용은 관리자 → 지식 Vault/scope → learning_control 잠금 순서에서 새 계획과 기존 계획을 비교합니다. 현재 날짜, epoch와 control version, scope head/설정 version, 고정 입력·결과·학습 이벤트·시도 원장의 내용 hash를 대조합니다. 원문과 hash는 CLI에 출력하지 않습니다. 조회/적용은 개인 학습 데이터 전체를 읽는 보수적인 방식이므로 이력이 크게 늘면 범위를 좁히는 최적화 비용이 생깁니다. 현재는 일부 입력을 놓치는 부분 비교보다 전체 대조를 사용합니다. 동시 변경·날짜 변경은 재조회가 필요하며 적용 중 오류/commit 실패는 모든 상태 전이와 전역 보류 해제를 rollback합니다.

당일 생성은 epoch에 승인 시각만 한 번 기록하고 Today POST 전에는 공개하거나 실행하지 않습니다. 예산 차단의 이전 상태, 다음 실행 시각과 시도는 보존합니다. 과거 미공개 생성은 기존 만료 저장을 재사용해 EXPIRED로 종료합니다. 채점은 기존 입력 검증과 시도 원장을 재사용합니다. 미채점 응답도 학습 이벤트 저장과 같은 계산 입력·단위/Recipe 연결 검증을 먼저 적용하며, 미지원 계산 version이나 필수 snapshot 누락은 REQUIRES_REVIEW로 보류합니다. 검사는 NULL 점수를 사용하고 결과/이벤트·새 시도를 만들지 않습니다. 통신 시도 소진은 실행 token/attempt를 새로 만들지 않고 FAILED·score NULL로 마감합니다. 영구 철회는 기존 무효화/효력 제외 이벤트 경로를 사용하며 단순 근거 만료는 수락된 채점을 취소하지 않습니다.

재현 가능한 최신 학습 입력은 기존 replay 입력 검사·현재 지식 검사로 확인합니다. 미준비 scope와 연결된 작업은 개별 보류하되 전역 보류는 명시적으로 해제할 수 있습니다. 개별 보류 replay에도 새 이벤트 필요를 병합할 수 있지만 자동으로 대기열에 되돌리지 않습니다. 최신 재계산을 등록하고 실제 게시할 때만 projection 신뢰 대기를 해제합니다. migration `0017_recovery_replay_heads`는 replay의 `recovery_heads`와 `closed_reason`을 추가합니다. 같은 epoch/source/head는 반복 등록하지 않고 새 FULL/head가 바뀌면 이전 replay를 `CANCELLED / RECOVERY_SUPERSEDED`로 보존하여 새 target에 수렴합니다. 점유 시 현재 head도 기록해 이후 같은 target의 최종 실패를 일반 재시도로 되살리지 않습니다.

실제 provider와 비용 정산은 5단계 범위입니다. 호출이 필요한 작업은 CLI에서 NOT_CONFIGURED로 보류하고, 명시적 개발/테스트 대역을 사용하는 내부 서비스 검증과 구분합니다. 현재 검증으로 실제 유료 호출·불확실한 비용의 복구를 완료했다고 판단하지 않습니다.

### 3.27 전체 학습 루프의 검증 계약

4-G-2는 개별 기능 검증을 여러 날짜·앱 재기동·복원 이후까지 연결합니다([Issue #94](https://github.com/maeng0830/personal-learning-app/issues/94)). 기존 지식 import·생성/채점 실행기·replay·복원 재개·조회 API와 React 화면을 그대로 사용합니다. 실제 LLM 제공자나 운영 기본값을 바꾸지 않으며 앱의 새 HTTP 경로·DB schema·의존성은 추가하지 않습니다.

| 시나리오 | 확인하는 결과 |
|---|---|
| 여러 날짜의 학습과 다음 복습 | 첫날 고확신 오답/정답/주관식 부분 점수를 반영한 뒤 다음 날짜의 due 단위가 우선 선정됩니다. 게시 version·Recipe 보정이 새 계획에 고정되고 8개 원본/결과/학습 이벤트가 중복 없이 이력·현황에 반영됩니다. |
| 재시도 중인 채점의 앱 종료·복원·재기동 | 주관식을 먼저 수락하고 통신 오류/Retry-After를 기록한 뒤 앱을 실제 종료합니다. 다음 날짜에 복원 준비·비밀번호 재설정·새 FULL·명시적 재개 후 새 앱/worker가 같은 답변/요청/작업에서 두 번째 시도를 처리합니다. 늦은 채점 이벤트를 원래 접수 순서로 계산하고 새 Today GET/기동이 다음 날 세션·유료 작업을 만들지 않습니다. |
| 자정 전후 검증 철회의 순서 | 미제출이 남은 공개 세션에서 자정 전에 무효화되면 현재 유효 문항 없음, 자정 뒤 무효화되면 자정 당시의 미제출 종료가 유지됩니다. 원래 점수/답변은 보존하고 GRADED→EXCLUDED 및 전체 projection 재계산으로 학습 효과만 제거합니다. |
| 실제 백업/격리 복원 이후 계산 게시 | 기존 pg_dump/pg_restore·TTY 준비/재개 검증을 최신 replay의 성공 게시까지 연결합니다. 예약 시각 자체는 보존하고 해당 시각 이후를 테스트 시계로 모사합니다. 복원된 이전 projection을 재검증하고 원본 DB와 응답/호출 원장에 영향을 주지 않습니다. |

실제 Chromium 검증은 기본 개발/테스트 fixture를 재사용합니다. 앱을 띄우기 전 지식·관리자·시계·명시적 ScriptedLearningLlmClient를 준비하는 fixture와 브라우저/서버 수명을 분리해 같은 DB의 앱 종료/재기동을 검증합니다. 날짜는 제어하되 monotonic 경과 시간을 유지해 lease/backoff가 진행하도록 합니다. 절대 시각 이동은 누적 경과 시간을 상쇄하며, 준비에 2분이 걸린 경우를 모사해 자정 전후 실제 무효화 시각도 확인합니다. 가상 질문에는 날짜를 넣어 서로 다른 날의 생성이 의도하지 않은 동일 질문 품질 실패로 바뀌지 않게 합니다. trace·스크린샷·영상·Cookie 저장 파일은 만들지 않습니다.

원래 접수 순서의 불변 입력을 순수 계산한 결과와 실제 게시된 단위/Recipe 값을 비교합니다. 게시 완료를 기다릴 때는 REPEATABLE READ snapshot으로 control과 projection을 함께 읽어 게시 전후의 값이 섞이지 않게 합니다. Recipe 식별자별 보정값·유효 응답 수를 비교하고 다음 날 생성 계획에 같은 보정값이 고정되는지 확인합니다. 계산식 자체의 정확성은 기존 독립 기대값 단위 검증으로 유지합니다. 실제 DB 중단/재연결·컨테이너 재생성·잘린 복원 rollback은 기존 전체 검증 명령으로 함께 확인합니다. 이 범위가 통과해도 실제 모델 품질·미확정 비용 복구·실제 Vault 정정·운영 배포·Windows/WSL 실사용을 완료했다고 판단하지 않습니다. 실행 결과와 한계는 [운영 기록](../operations.md#전체-학습-루프-통합-검증)을 따릅니다.

## 4. 날짜·생성·풀이 상태

### 4.1 생성 명령

`GET /api/v1/quiz/today`는 DB 시각 기준 날짜, 기존 세션 요약, 생성 상태, `generation_action=START/RESUME/NONE`, 사유를 반환합니다. 세션이 없으면 `session=null`입니다. 자리 세션·job·학습 단위 생성, 전날 종료 기록, lease 회수, 비용 예약을 하지 않습니다.

실제 오늘 화면 진입 이벤트에서만 GET 뒤 필요한 생성 POST를 보냅니다. React 재렌더·focus 복귀·폴링·프리페치의 조회 완료 콜백에 자동 POST를 연결하지 않습니다. 한 번의 화면 진입에서 무한 재요청하지 않으며 개발 중 StrictMode·두 탭의 중복 요청도 서버가 멱등 처리합니다.

POST는 인증·Origin/CSRF와 **현재** 날짜·기존 공개/종료 여부·설정·근거·남은 시도·비용 허용을 다시 검사합니다. 읽기 시 가능했던 동작은 예약/권한 보장이 아닙니다. 날짜를 요청 본문에서 선택하지 않습니다.

| 상태/조건 | GET의 동작 | POST/실행기 처리 |
|---|---|---|
| 세션 없음 또는 job 없는 PLANNED | 준비되면 START | 같은 날짜 UNIQUE로 세션과 job 최초 등록, 202. 조건 불충족은 새 행 없이 사유 반환 |
| 미설정·후보 없음·최초 비용 차단 | NONE | 각각 NOT_CONFIGURED / NO_ELIGIBLE_UNITS / BUDGET_UNAVAILABLE. 보완 후 실제 재진입으로 다시 판정 |
| 전역 `recovery_required=true` | NONE, RECOVERY_REQUIRED | 신규 생성/제출/작업 실행을 막고 관리·조회·import와 로컬 복구만 허용 |
| 당일 BLOCKED_BY_RECOVERY | 현재 epoch의 로컬 승인·projection·기존 snapshot/근거·설정·예산·남은 시도가 모두 허용되면 RESUME, 아니면 NONE과 사유 | 실제 화면 진입 POST만 같은 job을 재개. 승인만으로 실행기에 등록하지 않음 |
| 이미 QUEUED/RUNNING/RETRY_WAIT | NONE | 같은 job만 반환. 새 ID·슬롯·회차를 만들지 않음 |
| 당일 BLOCKED_BY_BUDGET, 공개 없음 | 고정 설정·예산·남은 시도가 허용되면 RESUME | 같은 job/snapshot/카운터를 재개. 조건이 그대로면 차단 유지 |
| READY/PARTIAL로 한 번이라도 공개됨 | NONE | 기존 세션 반환. 뒤에 문항이 줄어도 추가 생성하지 않음 |
| 종료·품질/통신 소진·최종 실패 | NONE | 최종 상태 반환. 다른 ID로 한도 초기화 금지 |
| 과거 날짜의 생성 job | NONE | EXPIRED로 정리. 과거 날짜 신규 호출/공개 금지 |

최초 등록과 비용 예약의 구체 결합은 5단계에서 확정합니다. 4단계는 명시적 테스트 비용 허용 입력으로 같은 분기를 검증합니다. 새로운 job이 생성 가능한 조건을 비용 구현 전까지 운영에서 우회하지 않습니다.

### 4.2 생성 결과와 0문항 처리

슬롯 상태는 `PENDING → GENERATING → VALIDATED` 또는 `EXCLUDED`이며, 통과 문항은 보존하고 실패 슬롯만 남은 품질 회차로 재생성합니다. 공개는 최종 트랜잭션에서 한 번만 합니다. 브라우저에 미완성 draft를 노출하지 않습니다.

| 결과 | generation_status | 세션 상태/동작 |
|---|---|---|
| 계획 수만큼 유효 문항 확보 | READY | READY로 공개 |
| 일부만 안전하게 확보, 나머지는 소진/차단 | PARTIAL | 실제 문항 수로 READY 공개. 이후 보충 없음 |
| 0개이고 일시 오류의 남은 통신 시도가 있음 | RETRY_WAIT | PLANNED 유지, 기존 job의 예정된 재시도만 수행 |
| 0개이고 비용 예약 불가 | BLOCKED_BY_BUDGET | PLANNED 유지, 당일 화면 재진입 POST만 재개 가능 |
| 등록 후 고정 근거 일부가 영구 무효, 안전한 완성 문항 있음 | PARTIAL | 해당 완성 문항만 공개, 미완성 생성 중단·당일 보충 없음 |
| 등록 후 고정 근거 일부가 영구 무효, 안전한 완성 문항 없음 | EMPTY | NO_VALID_ITEMS로 마감, 당일 추가 생성 없음 |
| 품질/통신 한도 소진 또는 영구 설정 오류, 0개 | FAILED | FAILED로 마감하고 사유 표시 |
| 전날 생성 미완료 | EXPIRED | ABANDONED, 초안·시도 이력 보존 |

후보가 **등록 전** 없으면 세션/job을 만들지 않으므로 나중에 지식을 동기화한 뒤 START할 수 있습니다. 반면 등록 후 지식 정정·철회로 고정 근거 중 일부라도 영구 무효가 되면 남은 생성을 중단하고 현재 안전한 완성 문항만 공개합니다. 없으면 당일 0문항으로 종료하고 다음 날 새로 출제합니다. 같은 날짜에 새 후보를 선정하거나 새 job으로 다시 생성하지 않는 정책은 확정했습니다. 일시적인 scope 차단·근거 만료를 영구 무효화와 혼동하지 않으며, 이는 4.3과 9.2의 유효성 규칙을 따릅니다.

등록된 job이 한도를 소진한 경우도 같은 날짜 재생성을 열지 않습니다. 상태 코드와 나머지 결과별 세부 전이는 여전히 검토 대상이며, 일시 오류의 허용 재시도·예산 차단의 기존 재개 경로를 이번 결정으로 종료하지 않습니다.

### 4.3 풀이·완료와 일시 차단

세션 진행 상태는 `PLANNED`, `READY`, `IN_PROGRESS`, `WAITING_FOR_GRADING`, `COMPLETED`, `COMPLETED_WITH_UNGRADED`, `NO_VALID_ITEMS`, `FAILED`, `ABANDONED`입니다. 공개 형식 READY/PARTIAL은 `generation_status`로 구분하고 첫 수락 답변부터 IN_PROGRESS입니다.

현재 풀이·점수 집계의 대상은 **공개된 문항 중 영구 무효화되지 않은 집합**입니다. 다만 전날의 미완료 종료 여부는 아래 자정 기준 집합으로 먼저 판정하고, 나중에 바뀐 현재 집합으로 이를 뒤집지 않습니다. 일시적인 scope 동기화 차단·비활성화·근거 만료는 그 문항을 영구 무효로 바꾸거나 과거 점수를 철회하는 근거가 아닙니다. 현재 게이트가 닫힌 미제출 문항은 숨기고 `availability=PAUSED_BY_KNOWLEDGE`와 사유를 표시합니다. 오늘 안에 조건이 회복되면 같은 문항을 계속 풀 수 있으며 새 문항을 생성하지 않습니다.

- 유효 미제출 문항이 남았으면 READY/IN_PROGRESS를 유지합니다. 일시 차단을 성공 완료로 처리하지 않습니다.
- 전부 제출했는데 채점 job이 남았으면 WAITING_FOR_GRADING입니다.
- 전부 제출했고 채점이 전부 확정 점수이면 COMPLETED입니다. 점수와 별개로 학습 반영이 아직 계산 중이면 그 상태를 추가 표시합니다.
- 최종 `UNCERTAIN`, `FAILED`, `SKIPPED_BUDGET`가 하나라도 남으면 COMPLETED_WITH_UNGRADED입니다. 점수는 NULL이고 미채점을 0점으로 합산하지 않습니다.
- 자정 기준 미완료로 마감된 세션을 제외하고, 영구 무효화로 유효 문항이 0개이면 NO_VALID_ITEMS입니다. 총점/분모는 0문항이면 상태와 관계없이 NULL이며 자동·수동 대체 출제는 없습니다.
- 자정 당시 유효 미제출 문항이 남았으면 ABANDONED입니다. 이미 제출된 답변·진행 중 채점은 유지하고, 자정 이후의 채점이나 문항 무효화로 이 종료 상태를 바꾸지 않습니다.
- 전날 모든 유효 문항을 제출한 세션은 채점을 계속합니다. 과거 완료 세션의 문항이 뒤에 무효화되면 유효 문항/점수·학습 효력을 다시 표시하되 원본 완료/무효화 이력은 보존합니다.

GET은 저장된 행과 DB 시각으로 **현재 유효 진행 상태**를 계산해 반환할 수 있지만 상태를 쓰지 않습니다. 날짜 종료의 실제 저장은 생성/제출 POST 또는 실행기의 짧은 날짜 정리 트랜잭션에서 수행합니다. 서버가 꺼져 있었어도 과거 답변 POST는 날짜 검사로 거부합니다. GET을 먼저 불러야 종료되는 구조를 만들지 않습니다.

공개된 전날 세션은 ABANDONED가 아직 DB에 저장되지 않았어도 불변 시각으로 자정 당시 상태를 재구성합니다. `deadline_at`은 세션 등록 시 UTC로 고정하고, 문항의 공개 시각은 한 번의 일괄 공개 시각인 세션의 `published_at`을 사용합니다. 다음 규칙을 적용합니다.

1. 자정 당시 필수 문항은 실제 공개된 VALIDATED 슬롯의 문항 중 `published_at < deadline_at`이고 `invalidated_at IS NULL OR invalidated_at >= deadline_at`인 문항입니다. 자정 전에 무효화된 문항은 제외하고 자정 이후 무효화된 문항은 자정 판정에 포함합니다.
2. 각 필수 문항은 `accepted_at < deadline_at`인 수락 답변이 있을 때만 자정 전에 제출한 것으로 봅니다. 채점 완료 시각은 사용하지 않습니다.
3. 이 집합에 미제출이 하나라도 있으면 현재 유효 문항 수와 관계없이 ABANDONED로 판정합니다. 실제 저장 시 종료 시각은 정리 실행 시각이 아닌 `deadline_at`, 사유는 `DATE_EXPIRED`로 남깁니다.
4. 자정 당시 미제출이 없었다면 현재 영구 무효 문항을 제외하고 0문항 → 채점 대기 → 최종 일부 미채점 → 전체 채점 완료 순서로 판정합니다. 당일에는 현재 집합으로 0문항 → 미제출 존재 → 채점 대기 → 최종 일부 미채점 → 전체 채점 완료 순서입니다. 공개되지 않은 PLANNED 작업은 별도 생성 종료 규칙을 따릅니다.

예를 들어 12월 1일 A는 제출하고 B는 미제출한 뒤 12월 2일 B가 무효화돼도, 날짜 정리와 B 무효화 중 무엇이 먼저 실행됐는지와 관계없이 ABANDONED입니다. 반대로 B가 마감인 12월 2일 00:00 전에 이미 무효화됐다면 B는 마감 필수 집합에 없으므로 A의 채점 결과에 따라 완료할 수 있습니다.

`invalidated_at`은 앱이 해당 효력 변경을 결정하는 트랜잭션에서 기록한 최초 DB 시각입니다. export의 `generated_at`이나 검증의 `checked_at`으로 소급 기록하지 않고, 재수입·후속 무효화에서 덮어쓰지 않습니다. 제출·최초 무효화는 동일한 세션/업무 잠금 경계에서 순서를 정하며 시각은 그 경계 안에서 읽습니다. import의 효력 변경·채점 결과 반영·날짜 정리는 같은 자정 판정 함수를 재사용하고, 이미 지난 날짜는 현재 문항 집합을 바꾸기 전에 마감 이력을 저장합니다. GET은 동일한 불변 시각으로 결과만 계산합니다.

## 5. 후보·Recipe·문항 검증

### 5.1 후보 제안

기존 `claim_eligibility` 규칙을 후보 필터와 실제 사용 직전에 적용합니다. 목표가 개념의 `learning_objectives`에 있고 필요한 모든 Claim이 학습·검증·출처·동기화·차단 조건을 통과해야 합니다. 한 Claim만 통과했다는 이유로 나머지 필수 전제를 생략하지 않습니다.

학습 상태가 최신으로 게시되지 않았거나 `projection_rebuild_required=true`이면 신규 생성은 `LEARNING_STATE_PENDING`으로 보류합니다. `recovery_required=true`인 동안에는 RECOVERY_REQUIRED가 우선이며 신규 생성·답변 제출도 보류합니다. 후보 선정은 다음 bucket 순서로 합니다.

1. 복습 예정일 도래 단위. 오래 밀린 항목, 오개념 위험, 약점, 중요도 순서를 역할에 맞게 비교합니다.
2. 이미 공부한 지식 중 아직 유효한 회상 평가가 없는 NEW 단위.
3. 나머지 이미 공부한 단위 중 최근 노출·중복 제한을 통과하는 보충 후보.

하루 기본 구성과 목표 난도는 다음과 같이 확정했습니다.

| 슬롯 | 형식·역할 | 숙련도 대비 목표 난도 gap |
|---|---|---|
| Q1 | 객관식·복습 | -0.4 |
| Q2 | 객관식·약점/고확신 오답 보완 | 0 |
| Q3 | 객관식·도전 | +0.3 |
| Q4 | 주관식·회상/설명 | 0 |

해당 역할의 후보가 부족하면 다른 안전한 후보를 쓰되 MCQ 슬롯을 주관식으로 바꾸거나 반대로 바꾸지 않습니다. 안전한 후보가 부족하면 문항 수를 줄이며 기존 근거·중복·노출 제한을 우회하지 않습니다. 문항마다 단위 하나를 사용하고, 객관식·주관식을 합쳐 같은 학습 단위는 하루 최대 1문항으로 확정했습니다. 날짜별 세션 하나 안에서 `(vault_id, concept_id, objective)`가 중복되지 않게 선정·공개 시 검사합니다. 같은 단위의 MCQ와 주관식을 연이어 풀어 앞 문항의 정답이 뒤 평가에 영향을 주는 일을 줄이기 위한 선택입니다. 같은 개념이라도 목표가 다르면 별도 단위이며, 서로 다른 안전한 후보가 부족하면 중복 출제 대신 문항 수를 줄입니다.

보충 후보는 **같은 학습 단위의 마지막 문제 공개 후 최소 24시간**이 지나야 선정할 수 있도록 확정했습니다. 날짜 변경이 아니라 실제 경과 시간을 기준으로 하며, 정확히 24시간이 지난 시점부터 허용합니다. 예를 들어 12월 1일 23:00에 공개했다면 12월 2일 08:00에는 보충 후보로 쓰지 않고 같은 날 23:00부터 쓸 수 있습니다. 풀이·채점 여부와 관계없이 마지막 공개 시각을 사용하며, 아직 미채점으로 NEW인 단위를 보충 후보로 바꾸지는 않습니다.

NEW와 due 후보에는 이 24시간 제한을 적용하지 않아 정상적으로 예정일이 도래한 복습을 누락시키지 않습니다. 하루 같은 단위 최대 1문항 제한은 모든 후보에 적용합니다. 보충 후보가 부족하면 최근 노출 제한을 우회하지 않고 문항 수를 줄입니다. 문제 fingerprint는 정규화한 질문·보기 내용의 hash로 비교하며 동일 session draft와 **마지막 공개 후 30일 미만인 문항**의 중복을 제외하도록 확정했습니다. 정확히 30일이 지나면 기간 제한에서 제외하되 나머지 출제 조건은 계속 검사합니다. 공개한 문항은 풀이 여부와 관계없이 비교하며, 동일 개념을 다른 질문으로 묻는 것은 이 중복 제한만으로 금지하지 않습니다. NEW·due 후보도 동일 문항의 30일 제한을 적용하며, 후보가 부족하면 제한을 우회하지 않고 부분 출제합니다. 의미가 비슷한 문제까지 판별하는 검증이 완료됐다고 주장하지 않습니다.

다양성은 서로 다른 개념/목표/영역을 우선하는 tie-break로 시작합니다. 안전한 후보 수보다 문항 수를 우선하거나 제한을 우회해 외부 지식을 섞지 않습니다. bucket 안의 동률은 overdue 시각·오개념 수·theta·importance·최근 공개 시각·안정 ID 순서로 결정하고 전체 선정 입력을 저장합니다. 고급 망각확률/가중치 최적화는 초기 구현의 선행 조건이 아닙니다.

### 5.2 Recipe와 초기 문항 난도

Recipe는 형식·목표·추론 깊이·맥락 복잡도와 prior version으로 식별합니다. 기본 `a=1`, 목표 난도는 `theta + gap`이며 gap은 복습 -0.4, 약점 보완/표준 0, 도전 +0.3, 주관식 표준 0으로 확정했습니다. 5.1의 역할에 맞는 목표를 사용하며 모든 단위를 같은 역할의 문제로만 묻지 않습니다.

초기 문항 난도는 서버의 고정 Feature prior와 Recipe 보정값으로 계산하며 기본표는 다음과 같이 확정했습니다. 아래 각 항목의 값을 합산한 것이 `feature_prior`입니다.

| 항목 | 초기 기본값 |
|---|---|
| 학습 목표 | RECALL -0.8 / UNDERSTAND -0.3 / COMPARE 0 / APPLY +0.4 / ANALYZE +0.8 |
| 추론 깊이 1~4 | 0 / 0.2 / 0.5 / 0.8 |
| 맥락 복잡도 1~4 | 0 / 0.15 / 0.3 / 0.45 |
| 문제 형식 | MCQ 0 / 주관식 +0.2 |

예를 들어 APPLY·추론 깊이 2·맥락 복잡도 2·주관식의 기본값은 `0.4 + 0.2 + 0.15 + 0.2 = 0.95`입니다. 현재 Recipe 보정값이 +0.1이면 문항 난도는 1.05로 고정합니다. 이 예시는 초기 추정식의 계산이며 실제 문제의 난도를 측정한 결과가 아닙니다.

가능한 Recipe 중 목표 난도에 가장 가까운 것을 고르고 동률은 안정 ID 순서로 결정합니다. 목표는 선정 기준이며 기본표와 보정값이 만드는 실제 문항 난도가 목표와 정확히 같아야 하는 것은 아닙니다. 개념의 importance를 문항 난도로 대입하지 않습니다.

`estimated_b = clamp(feature_prior + calibration_offset, -3, 3)`을 문항 생성 시 고정합니다. LLM이 반환한 자기평가 난도로 덮어쓰지 않습니다. 이 값은 설명 가능한 초기 heuristic이며 심리측정학적으로 검증된 난도가 아닙니다. 실제 문항 품질·난도 평가는 5단계의 별도 평가입니다.

### 5.3 생성 결과의 검사

MCQ는 고유한 선택지 ID 4개, 단일 정답, 짧은 해설과 허용 근거 참조를 요구합니다. 주관식은 최대 점수 3의 rubric, 필수 key point와 짧은 정답 예시를 포함합니다. 생성 자체점검도 같은 QUIZ_GENERATION 출력에 포함하며 별도 유료 Critic을 두지 않습니다.

strict JSON/필드·문자열 상한·형식 일치·근거 ID·정답 참조·중복·fingerprint를 서버에서 검사합니다. 문항 본문 최대 4,000자, 보기당 1,000자, rubric/해설 각각 8,000자, 슬롯에 제공하는 핵심 Claim 최대 8개를 초기 제안으로 둡니다. 4 KiB의 기존 관리 API 입력 제한과 문항 생성 응답 상한을 혼동하지 않습니다.

구조 검사가 의미적 정답성·오답 보기 품질까지 보증하지는 않습니다. 대역은 흐름 검증용 가짜 문제이며 실제 LLM 품질을 주장하지 않습니다. 공개 직전 현재 게이트와 고정 내용 hash/맥락을 다시 확인하고 늦은 지식 변경에 해당하는 슬롯은 공개하지 않습니다.

## 6. 답변 수락과 채점

### 6.1 멱등 제출

`POST /api/v1/quiz/items/{item_id}/answers`는 `submission_key` UUID, `question_version` 정수, `confidence` 정수 1~4와 형식별 answer만 받습니다. MCQ는 `choice_id`, 주관식은 `text`입니다. 주관식은 앞뒤 공백 제거 후 비어 있지 않은 최대 4,000 코드 포인트·UTF-8 16 KiB이며 전체 JSON은 24 KiB까지라는 제안입니다. 이 경로만 제한을 확장하고 로그인/관리 JSON의 기존 4 KiB 제한은 유지합니다.

서버는 다음 순서를 하나의 짧은 트랜잭션으로 처리합니다.

1. 관리자 인증·Origin/CSRF와 입력 형식을 확인합니다.
2. 동일 `submission_key`가 이미 있는지 확인합니다. 정규화된 item/version/answer/confidence가 같으면 기존 응답·현재 처리 상태를 반환하고, 다르면 `409 SUBMISSION_CONFLICT`입니다. 이미 수락한 동일 요청은 날짜가 바뀌어도 조회하듯 재전달할 수 있습니다.
3. 새 제출이면 DB 시각 기준 당일·공개 여부·현재 게이트·내용 hash·문항 영구 유효성을 검사합니다. 다른 키로 이미 답한 문항은 `409 ALREADY_ANSWERED`입니다. 충돌 응답에 기존 답변 원문을 포함하지 않습니다.
4. `learning_control` 잠금 아래 불변 접수 순번과 DB `accepted_at`을 부여하고 정규화 답변·확신도·당시 학습/문항/지식 snapshot을 저장합니다.
5. MCQ는 정답 ID 비교로 결과·학습 이벤트를 함께 저장합니다. 주관식은 먼저 원본과 job을 저장합니다. 외부 채점은 commit 뒤에만 실행합니다.
6. commit 직전 인증·문항·날짜 조건을 다시 확인합니다. 기존 수락 요청의 멱등 반환은 과거 날짜/현재 문항 차단 때문에 원본이 사라졌다고 응답하지 않습니다.

접수 순번은 BIGSERIAL 할당 순서를 commit 순서로 가정하지 않습니다. 전역 행 잠금 아래 할당하고 답변과 함께 commit해 서버가 수락한 순서를 직렬화합니다. UNIQUE와 필요 시 SAVEPOINT로 두 탭·키 중복 경쟁을 수렴시키고, 실패한 제출로 사용자 완료나 학습 효과를 만들지 않습니다.

성공은 `201`(최초)/`200`(동일 재요청), `response_id`, `submission_status=SAVED`, `grading_status`, `learning_status`를 반환합니다. 주관식이 저장됐다고 채점·학습 완료라고 표시하지 않습니다. 통신 오류 시 같은 키를 유지해 재요청하며 키는 UI의 해당 답안 시도 동안 메모리에 보존합니다. 새로고침 후에는 서버의 응답 유무를 먼저 조회합니다. 답변/인증 정보를 브라우저 영속 저장소에 자동 저장하지 않습니다.

### 6.2 주관식 채점

채점 입력은 저장된 질문·rubric·허용 근거·원본 답변입니다. 새 모델 설정이나 최신 Wiki 본문으로 과거 입력을 바꾸지 않습니다. 출력은 0~3의 정수 점수, key point별 충족/누락, 오류 주장, 짧은 feedback, 불확실 사유입니다. 출력 형식·rubric 범위 위반은 성공으로 취급하지 않습니다. 모델의 자기확신 수치 하나만으로 신뢰성을 승인하지 않으며 실제 품질 조건은 5단계에서 확정합니다.

| 결과 | grading_status | 학습 효과 |
|---|---|---|
| 정상 점수 확정 | GRADED | 정규화 점수를 가진 GRADED 이벤트 등록 |
| 허용된 재시도 진행 | PENDING / RETRY_WAIT | 아직 점수 없음, 대기 유지 |
| 최종 불확실 | UNCERTAIN | score NULL, 최종 미채점 |
| 통신 소진·영구 오류·출력 계약 최종 실패 | FAILED | score NULL, 최종 미채점 |
| 비용 예약 불가 | SKIPPED_BUDGET | score NULL, 최종 미채점·자동 부활 없음 |
| 문항의 영구 무효화 | INVALIDATED | 점수 이력이 있으면 보존하되 효력 제외, 진행 중 결과는 채택하지 않음 |

채점 작업은 제출 당시 유효했던 근거 snapshot으로 처리합니다. 수락 이후의 단순 scope 비활성화·일시 동기화 실패·시간 경과에 따른 근거 만료만으로 이미 수락한 답변을 삭제하거나 기존 학습 효과를 철회하지 않습니다. 실제 내용 변경·검증 철회·차단 이슈 등 영구 무효화는 실행 전/결과 commit 때 확인합니다. 사용자 로그아웃·인증 세션 만료는 이미 수락한 채점의 취소가 아닙니다.

초기 정책에는 수동 재채점이나 최종 미채점 자동 재등록이 없습니다. 자기평가는 나중에 제공해도 참고 데이터일 뿐 점수를 대체하지 않습니다. 무효화된 문항의 정답/해설을 정상 지식처럼 재노출하지 않습니다.

이미 GRADED였던 결과는 무효화되더라도 원래 점수/feedback을 이력에 보존하고, 별도의 문항 효력·EXCLUDED 이벤트로 현재 합계와 학습 계산에서 제외합니다. `grading_outcomes`를 INVALIDATED 점수 NULL로 덮어쓰지 않습니다. 아직 결과가 없던 문항만 점수 없는 INVALIDATED 결과로 마감할 수 있습니다.

## 7. 영속 작업과 늦은 결과

작업 상태는 `QUEUED`, `RUNNING`, `RETRY_WAIT`, `BLOCKED_BY_BUDGET`, `BLOCKED_BY_RECOVERY`, `SUCCEEDED`, `FAILED`, `CANCELLED`를 기본으로 합니다. BLOCKED_BY_BUDGET는 생성 작업만 사용하며 채점은 SKIPPED_BUDGET 결과와 함께 끝냅니다. BLOCKED_BY_RECOVERY는 생성·채점·replay 모두에 적용합니다. 생성 세션의 `generation_status`에도 BLOCKED_BY_RECOVERY를 반영하며 사용자 진행 상태와 구분합니다. replay에는 LLM/비용 상태를 넣지 않습니다.

### 7.1 실행·호출 카운터

1. 실행기는 control → 세션(생성/채점) → job 순서로 `FOR UPDATE SKIP LOCKED`를 적용해 due 작업을 선택하고, 기존 점유 함수로 새 UUID token·만료와 생성 상태를 저장한 뒤 commit합니다. 초기 job-only 제안에서 현재의 세션/job 원자적 상태 갱신에 맞춰 구체화했으며, job 잠금 이후 앞 순서의 지식·control·세션 잠금을 기다리지 않습니다.
2. 별도 준비 트랜잭션에서 현재 job/token/lease·세션 날짜·문항 유효성과 요청 snapshot을 확인합니다. 호출 시도 행을 먼저 commit하고 DB 연결을 반환한 뒤 클라이언트를 실행합니다. 5단계에서는 이 트랜잭션에 실제 월 비용 예약을 함께 넣습니다.
3. 결과 반영은 현재 token·DB 시각의 lease와 업무 상태를 다시 검사하는 짧은 트랜잭션입니다. 만료·교체된 token은 현재 job/문항/답변/학습 효과를 바꾸지 못합니다. 외부 호출의 정확히 한 번 실행은 보장하지 않습니다.

점유 후보는 QUEUED 또는 다음 실행 시각이 된 RETRY_WAIT와 lease가 만료된 RUNNING이며 BLOCKED_BY_RECOVERY는 포함하지 않습니다. 전역 recovery_required는 control 잠금 아래 확인하고, 호출 준비/결과 반영 트랜잭션에서도 다시 검사합니다. 점유 트랜잭션이 잡은 job 잠금을 유지한 채 전역 행을 뒤늦게 잠그지 않습니다. 전역 검사 직후 복원 준비가 진행돼도 최종 token·epoch 검사로 기존 실행 결과가 반영되지 않게 합니다.

초기 제안은 외부 요청 timeout 60초, 작업 lease 120초, 호출 준비/최종 commit 여유 15초입니다. 남은 lease가 요청 timeout+여유보다 짧으면 호출 전에 갱신하거나 회수하고 새 실행 token을 사용합니다. 긴 DB 트랜잭션으로 이 시간을 확보하지 않습니다. 실제 제공자의 지원 timeout은 5단계에서 검증합니다.

동일 논리 요청의 통신 시도는 최초 포함 3회입니다. 지수 backoff는 2초·4초에 bounded jitter를 더하고 유효한 Retry-After가 더 길면 이를 우선합니다. 날짜가 지나면 생성의 다음 호출을 수행하지 않습니다. 인증·설정·영구 quota·예산 오류는 자동 재시도하지 않습니다. SDK 자동 재시도는 5단계에서도 비활성화합니다.

품질 회차도 슬롯별 최초 포함 3회이며 통신 재시도와 분리합니다. 정상 통신 응답의 검증 실패만 품질 회차를 소비합니다. 서버 종료로 호출 후 결과가 유실되면 이미 시작한 통신 시도는 사용한 것으로 남깁니다. 품질 피드백으로 입력이 바뀌면 새 논리 요청을 만들지만, 통신 소진/영구 오류를 새 요청 ID로 우회하지 않습니다. batch 비용은 호출 한 건이며 슬롯 수로 중복 계산하지 않습니다.

예를 들어 Q1/Q2는 통과하고 Q3만 실패하면 Q1/Q2를 다시 생성하지 않습니다. Q3의 새 품질 입력으로 요청 R2를 만들 수 있지만 R1의 통신 3회가 소진돼 결과조차 없었다면 R2를 만들어 소진을 초기화하지 않습니다. 유효 문항이 있으면 PARTIAL, 없으면 최종 FAILED입니다.

### 7.2 회수·취소

만료된 lease를 회수해도 input snapshot·request ID·시작한 시도/품질 회차·validated 문항은 유지합니다. 새 token으로만 실행하고 오래된 결과는 감사/호출 이력과 현재 업무 결과를 구분합니다. 유료 호출이 포함되면 오래된 실행이라도 usage/미확정 비용 기록을 버릴 수 없으므로, 그 정산 처리는 5단계의 비용 계약으로 확장해야 합니다.

생성 결과 commit 직전 날짜가 바뀌면 공개를 취소하고 EXPIRED로 정리합니다. 답변이 수락된 주관식 채점은 날짜가 지나도 계속합니다. 반복 회수 자체로 외부 호출이 무제한 늘지 않게 새 호출은 항상 미사용 attempt 번호를 확보해야 합니다. DB 장애는 기존 answer/job를 삭제하지 않으며 다음 기동에서 같은 작업을 확인합니다.

## 8. 기본 학습 계산과 복습 일정

다음 수치와 공식은 **초기 구현을 위한 heuristic**입니다. 숙련도 계산식·복습 간격·고확신 오답 기준과 Recipe 보정식을 초기 구현 기준으로 확정했습니다. 초기 문항 난도 prior와 역할별 목표 난도 gap도 5.1~5.2의 기준으로 확정했으며 수치 계산의 반올림·snapshot 계약은 8.4의 구현 기준으로 고정했습니다. 개인 능력을 과학적으로 확정한 값이나 FSRS/정통 IRT 추정치로 표시하지 않습니다. 현재 알고리즘은 `simple-learning-v1`과 완전한 파라미터 snapshot을 가지고, 이전 계산기를 유지해 과거 입력을 재현할 수 있어야 합니다.

### 8.1 숙련도

초기 숙련도 계산은 아래 식으로 확정했습니다. 초기 `theta=0`, `uncertainty=1`이며 문항마다 학습 단위 하나·기여 가중치 1을 사용합니다. MCQ 점수는 0 또는 1, 주관식은 정수 점수를 3으로 나눈 정확한 비율을 입력으로 사용합니다. 미채점·무효 응답은 이 계산에 넣지 않습니다.

```text
p = 1 / (1 + exp(-(theta_before - item_estimated_b)))
error = normalized_score - p
theta_after = clamp(theta_before + 0.15 * contribution_weight * error, -3, 3)
uncertainty = 1 / (1 + effective_answer_count)
```

theta와 문항 난도가 같으면 기대 점수 p는 0.5입니다. 기여 가중치 1일 때 정답은 theta를 0.075 올리고 오답은 0.075 내립니다. 주관식 1/3점은 0.025 내리고 2/3점은 0.025 올립니다. 범위 경계에서는 -3~3으로 제한합니다. 이는 식을 설명하는 계산 예시이며 실제 학습 효과의 측정 결과가 아닙니다.

확신도는 위 식의 가중치가 아닙니다. uncertainty는 유효 표본 수를 보여주는 단순 지표이며 확률적 신뢰구간이라고 부르지 않습니다. 유효 정답/부분/오답 수와 마지막 유효 답변 시각을 별도로 집계합니다. `normalized_score=1`은 성공, `0<score<1`은 부분, `0`은 실패입니다.

### 8.2 복습 일정

스케줄은 난도와 별도로 계산합니다. 초기 복습 간격은 `interval_days=1`, 상한 30일이며 다음 규칙으로 확정했습니다. 이는 운영 시작을 위한 정책이며 학습 효과가 검증된 최적 간격이라는 뜻은 아닙니다.

| 유효 점수 | 새 간격 |
|---|---|
| 0 | 1일 |
| 0 < score < 1 | `max(1, floor(previous_interval / 2))`일 |
| 1 | `min(30, max(2, 2 * previous_interval))`일 |

`next_review_at = accepted_at + interval_days * 24시간`입니다. 채점 완료 시각·replay 시각을 기준으로 다시 미루지 않습니다. 예를 들어 12월 1일 10:00에 제출한 답변이 12월 2일 채점돼도 새 일정의 기준은 12월 1일 10:00입니다. 이미 지난 due는 그대로 두어 다음 선정에서 overdue로 처리합니다. 유효 답변이 전혀 없으면 NEW·next_review_at=NULL로 두고 NEW bucket에서 선정합니다.

초기 상태에서 계속 정답이면 간격은 2일 → 4일 → 8일 → 16일 → 30일 → 30일입니다. 기존 간격이 7일일 때 부분 정답이면 3일, 1일일 때 부분 정답이면 1일로 계산합니다. 미채점·무효 응답은 간격 갱신에 넣지 않으며, 나중에 정책을 변경해도 과거 입력의 간격 규칙·version을 현재 설정으로 덮어쓰지 않습니다.

확신도는 정답·피드백을 보기 전에 답변과 함께 제출하는 사용자의 자기평가이며, 1~4 중 값이 클수록 자신의 답이 맞다고 확신한다는 뜻입니다. LLM이 반환하는 신뢰도나 실제 채점 점수와 구분합니다. 고확신 오답은 확신도 3·4로 제출했지만 최종 채점 점수가 0인 답변으로 확정했습니다.

같은 학습 단위 `(vault_id, concept_id, objective)`의 답변에서 미채점·무효 응답을 먼저 제외하고, 원래 접수 순번 기준 최근 최대 5개를 선택합니다. 그중 `normalized_score == 0 && confidence >= 3`인 개수를 오개념 위험 수치로 사용해 due/보충 후보의 우선순위를 높입니다. 유효 답변이 5개 미만이면 존재하는 답변만 세며 없으면 0입니다. 주관식 부분 정답은 고확신 오답 수에 넣지 않습니다.

이 수치는 복습에서 다시 확인할 참고 신호이며 기술적 사실 오류의 확정 판정이나 Vault 수정 요청으로 자동 승격하지 않습니다. 숙련도·복습 간격에는 확신도로 인한 추가 가중치나 감점을 적용하지 않습니다. 지연 채점·문항 무효화 시 전체 replay에서 유효 답변 집합과 최근 5개를 다시 구해 같은 기준으로 계산합니다.

### 8.3 Recipe 보정

Recipe는 객관식·개념 비교·추론 깊이처럼 출제 조건을 조합한 유형입니다. 동일 Recipe의 유효 채점 응답을 개인 사용자 기준으로 누적하며 아래 보정식·계수 0.05·누적 범위 -1~1을 확정했습니다. 원래 문항의 난도·점수를 나중에 바꾸지 않고, 다음 문항에 사용할 보정값만 갱신합니다. 미채점·무효 응답은 제외합니다.

```text
offset_after = clamp(offset_before - 0.05 * contribution_weight * error, -1, 1)
```

예를 들어 기대 점수 p가 0.5이고 기여 가중치가 1이면, 정답은 보정값을 0.025 내리고 오답은 0.025 올립니다. 누적값은 -1~1에서 제한합니다. 이는 수식의 계산 예시이며 실제 문항 난도를 측정한 결과가 아닙니다.

예상보다 어려워 오답이 많으면 error가 음수이므로 offset이 올라갑니다. 숙련도 갱신과 같은 error를 사용하되 서로 다른 상태로 보존합니다. 충분한 데이터가 없는 개인 보정이며 문항 난도 calibration이 객관적으로 확정됐다고 해석하지 않습니다. 설정/계산 버전이 바뀌면 새 Recipe version을 만들고 원래 ID의 의미를 조용히 바꾸지 않습니다.

동일 입력은 같은 순서·반올림 규칙으로 계산합니다. IEEE-754 double과 소수점 12자리 결과 반올림을 사용하고 NaN/Inf를 거부합니다. 구체적인 반올림 위치·허용 오차와 입력 계약은 아래 구현 기준을 따릅니다.

### 8.4 순수 계산 모델의 구현 계약

[learning.py](../../backend/src/personal_learning_app/learning.py)의 `estimate_item_difficulty`, `target_item_difficulty`, `replay_learning`을 구현했습니다. 이 모듈은 계산 입력과 결과만 다루며 DB·HTTP·LLM·현재 시각·환경 설정에 접근하지 않습니다. 지금은 계산 기반과 테스트를 먼저 추가한 단계이며, 후속 출제 서비스·채점/replay 작업에서 호출합니다. 운영 경로에 아직 연결하지 않았다는 이유로 학습 기능을 사용할 수 있다고 표시하지 않습니다.

`LearningParameters`는 `algorithm_version=simple-learning-v1`, `prior_version=recipe-prior-v1`과 계산 계수·범위·기본표·반올림 자릿수 전체를 담는 불변 snapshot입니다. 신규 입력은 코드의 `V1_PARAMETERS`를 사용해 전체 값을 저장합니다. 과거 snapshot을 읽을 때 필드 누락·미지원 버전·해당 버전과 다른 계수를 거부하며 현재 기본값으로 채우지 않습니다. 새 정책은 새 버전 구현으로 추가하고 v1의 의미를 바꾸지 않습니다. DB replay에서 읽기 실패를 `REQUIRES_REVIEW`로 연결하는 처리는 4-E의 범위입니다.

`LearningObservation`은 원래 response ID·접수 순번, 학습 단위/Recipe identity, 고정 난도, 정수 점수/최대 점수 또는 NULL, 확신도, 기여 가중치, 접수 시각, 현재 유효성과 파라미터 snapshot을 받습니다. 기존 지식의 식별자·학습 목표 타입을 재사용하며 문항 형식과 점수 범위·단위/Recipe 목표 일치를 검사합니다. bool의 수치 변환·문자열 수치·NaN/Inf·범위 밖 입력을 거부합니다. 접수 시각은 timezone이 있어야 하고 UTC로 정규화하며, 최대 복습 간격을 더할 수 없는 시각도 거부합니다.

`valid`는 사용자 요청의 승인 필드가 아니라 향후 DB 서비스가 지식 효력·무효화 이력으로 확정할 내부 계산 입력입니다. 순수 계산기가 출제 게이트·인증·검증을 대신하지 않습니다. 입력의 접수 순번과 response ID가 중복되면 미채점·무효 입력이어도 `DUPLICATE_LEARNING_INPUT`으로 거부합니다. 순서가 다른 입력은 접수 순번으로 정렬하고 유효한 채점 응답만으로 전체를 계산합니다. 출력은 불변 단위/Recipe 상태 tuple이며 유효 응답이 없는 단위/Recipe는 결과에서 빠집니다. 전체 projection 교체 저장은 3.11에서 구현하며 지식/실행 경계를 검사하는 최종 게시 트랜잭션은 후속 단계에서 연결합니다.

수치 계산은 다음 기준으로 고정했습니다.

- 정수 점수와 최대 점수를 원본으로 보존하고 나눗셈 결과를 0.33 같은 표시 값으로 바꾸지 않습니다. 확률·오차 계산 중에는 별도로 반올림하지 않습니다.
- 매 응답의 theta·Recipe 보정값은 범위를 제한한 뒤 Python `round`로 소수점 12자리에서 반올림합니다. uncertainty·최종 문항 추정 난도·목표 난도도 12자리로 반올림하며 다음 단계는 저장된 결과를 사용합니다. Python의 double 연산과 ties-to-even 반올림을 기준으로 합니다.
- 목표 난도는 숙련도에 역할별 gap을 더한 값입니다. 실제 추정 난도는 -3~3으로 제한하지만 목표 자체는 예를 들어 theta=3의 도전에서 3.3일 수 있습니다. 가능한 Recipe 중 가까운 것을 고르는 선정 처리는 4-D에서 연결합니다.
- 복습 간격·표본 수·고확신 오답 수는 정수로 계산하며 최근 답변 집합은 미채점·무효 응답을 먼저 제외합니다. 다음 복습은 마지막으로 처리한 접수 순번의 원래 `accepted_at`에 간격을 더합니다.
- [계산 테스트](../../backend/tests/test_learning.py)의 연속 응답 골든 값은 독립적인 Decimal 60자리 계산으로 고정했으며 절대 허용 오차 1e-10·상대 허용 오차 0을 사용합니다. snapshot 왕복·채점 완료 순서의 모든 순열·앞선 응답 무효화에 따른 비선형 재계산·공유 Recipe·각종 입력 경계를 확인합니다. 과거 입력은 [고정 v1 JSON fixture](../../backend/tests/fixtures/learning-v1-observation.json)로 검증하며 현재 기본값에서 재생성하지 않습니다. 추론 깊이·맥락 복잡도·형식의 각 단계도 독립 기대값으로 검증해 같은 버전의 기본표가 실수로 변경되는 것을 감지합니다.

DB의 이벤트 적재·지식 head/source version 검사·게시·lease/fencing은 아래 후속 작업 계약이며 순수 계산 함수만으로 그 동시성 검증을 완료했다고 표시하지 않습니다.

## 9. 지연 채점·무효화·replay

### 9.1 입력과 projection 분리

확정 점수와 당시 입력은 `learning_events`에 불변으로 등록합니다. 모든 결과는 원래 `receipt_seq` 순서로 처리하고 제출 당시 b·Recipe·가중치·학습 파라미터 version을 사용합니다. 당시 계산했던 expected/delta만 복사하지 않고, 앞선 응답 제외가 뒤 응답의 `theta_before`를 바꾸면 expected도 다시 계산합니다. 원래 문항 난도는 고정입니다.

초기 구현은 단일 사용자의 **전체 유효 응답을 원래 서버 접수 순서로 replay하여 모든 단위/Recipe를 함께 게시**하는 방식으로 확정했습니다. 미채점·무효 응답은 계산에서 제외하고 당시의 난도·알고리즘/설정 입력을 유지하며 외부 재채점은 하지 않습니다. 공유 Recipe와 지연 채점의 의존성을 빠뜨리지 않도록 전체를 계산하는 대신 이력이 늘면 계산량도 증가합니다. 데이터가 많아졌을 때 측정 후 대상 범위를 최적화하며, 호출마다 전역 쓰기 잠금을 오래 잡은 채 전체 계산하지 않습니다. 짧은 전역 학습 쓰기의 직렬화는 확정했으며 적용 범위와 잠금 순서는 10절을 따릅니다.

1. 채점 확정 또는 영구 무효화 트랜잭션에서 이벤트·`source_version` 증가·replay 필요 등록을 함께 commit합니다. 같은 원인의 재처리로 version이나 효과가 중복 증가하지 않습니다.
2. replay 실행기는 짧은 잠금 아래 target version을 고정합니다. 별도 일관된 읽기 snapshot에서 이벤트·당시 입력·관련 지식 head 벡터를 읽고 version이 target과 다르면 다시 시작합니다. 여러 READ COMMITTED 조회의 혼합을 피합니다.
3. DB 연결을 반환한 뒤 CPU 계산을 수행합니다. 미채점과 target 시점까지 EXCLUDED된 응답을 빼고 원래 순번으로 모든 단위/Recipe를 초기값부터 계산합니다.
4. 최종 트랜잭션에서 지식 head 벡터·`source_version`·replay token/lease를 재검사합니다. 같을 때만 모든 projection을 교체하고 `published_source_version=source_version`으로 commit합니다. 다르면 결과를 게시하지 않고 최신 target의 후속 작업을 남깁니다.

`source_version != published_source_version` 또는 `projection_rebuild_required=true` 동안 신규 출제를 보류하고 UI는 학습 상태 계산 중임을 표시합니다. 일반 계산 대기 중에는 이미 공개된 유효 문항의 제출을 허용하지만 전역 복원 보류 중에는 제출도 막습니다. 새 채점/이벤트가 들어오면 이전 replay를 덮어쓰지 못하게 합니다. replay의 최종 게시가 source version·지식 head·실행 token·lease·recovery epoch를 모두 확인하고 성공했을 때만 projection_rebuild_required를 해제합니다. 초기 전역 보류는 단순성과 정확성을 위한 비용이며, 영향받지 않은 단위만 별도로 허용하는 최적화는 후속 범위입니다.

예를 들어 A의 접수 순번 10, B의 순번 11인데 B가 먼저 채점되면 일단 B만의 유효 projection을 게시할 수 있습니다. A가 나중에 채점되면 A→B로 다시 계산합니다. 이후 A 문항이 무효화되면 B만 남겨 계산합니다. B가 제출될 때 고정된 난도·설정은 세 경우 모두 유지합니다.

### 9.2 지식 변경과 효력

문항 공개·조회·새 제출 시 현재 게이트와 고정 내용 hash/맥락을 확인합니다. 동일 내용·유효한 검증을 유지한 단순 FULL 재게시만으로 과거 응답을 무효화하지 않습니다. 검증 revision이 바뀌어도 같은 내용을 다시 유효하게 확인한 경우는 현재 게이트와 사실 변경 여부를 대조하며 기존 snapshot을 덮어쓰지 않습니다.

내용 hash 변경·핵심 Claim 제거/비활성화·검증 철회/모순·미해결 차단의 경우 관련 문항을 영구 INVALIDATED로 처리합니다. 개념의 단순 제목/정렬 변경, scope의 일시적인 SYNCING/BLOCKED, 관리자 경로 변경/비활성화만으로 과거 학습 성공을 지우지 않습니다. 새로운 스냅샷이 사실을 바꾸었는지 판단할 근거가 없으면 영향을 받는 문항의 사용을 보류하며 LLM으로 의미 동일성을 추측하지 않습니다.

새 head 활성화와 의존 문항 무효화·응답 효력 EXCLUDED·학습 source version 증가·replay 등록은 **같은 import 트랜잭션**입니다. 중간 실패는 import 전체를 rollback합니다. 장시간 replay를 import 안에서 실행하지 않습니다. NOOP는 같은 무효화/이벤트를 다시 만들지 않습니다. 검증이 뒤에 회복돼도 기존 무효 문항과 제외 응답을 자동 부활시키지 않으며 새 문항으로 평가합니다.

의존 문항을 새로 무효화하기 전에 관련 전날 세션의 마감 여부를 자정 기준으로 확정합니다. 이 마감과 최초 `invalidated_at`·효력 제외도 같은 트랜잭션에 포함하며, 이미 마감된 ABANDONED는 현재 유효 문항 감소로 완료/NO_VALID_ITEMS로 바꾸지 않습니다. 점수·학습 효과는 현재 유효성에 따라 별도로 재계산합니다.

### 9.3 복원과 재현 불가

기존 로컬 `personal_learning_app.recovery` CLI를 확장합니다. 현재 `prepare-restore`는 토큰 폐기·scope 차단에 더해 전역 복구 보류와 미완료 생성/주관식 채점/replay 작업의 보류를 제공합니다. 작업의 입력·원래 상태·다음 실행 시각을 보존하고 token/lease와 생성 재개 승인을 해제하며, 반복 실행은 같은 epoch를 유지합니다. `resume-jobs`의 계획 조회·원자적 재검사/적용과 기존 실행기/projection 복구를 연결했습니다. 현재 실제 제공자/비용은 미연결이며 호출이 필요한 운영 작업은 보류합니다. 구현 범위는 3.26, 사용법은 [운영 문서](../operations.md#학습-작업의-명시적-재개)를 따릅니다.

#### 9.3.1 복원 준비와 실행 차단

웹 앱·작업 실행기가 중지된 복원 대상에서 prepare-restore를 실행합니다. 토큰 전체 폐기·모든 scope 차단과 함께 다음을 한 트랜잭션으로 반영합니다.

1. learning_control에 새 복구 식별자인 `recovery_epoch` UUID를 기록하고 `recovery_required=true`, `projection_rebuild_required=true`로 설정합니다. 이미 같은 복구가 보류 중이면 epoch·기록한 이전 작업 상태를 유지해 재실행할 수 있습니다. 재개 후 다시 복원 준비를 시작하면 새 epoch를 발급합니다.
2. 생성·채점·replay의 **미완료 작업만** BLOCKED_BY_RECOVERY로 바꾸고 이전 상태·epoch를 기록합니다. 이미 보류된 작업은 기존 recovery_previous_status를 계승하고 BLOCKED_BY_RECOVERY를 이전 상태로 중첩 저장하지 않습니다. 실행 token·lease와 기존 생성 재개 승인을 해제합니다. 작업/논리 요청 ID·설정/입력 snapshot·시작한 시도/품질 회차·backoff의 다음 실행 시각·검증된 draft는 보존합니다.
3. 원본 답변·확정 점수/feedback·학습 입력·이미 완료/최종 실패/최종 미채점 작업을 보존합니다. SUCCEEDED/FAILED/CANCELLED와 UNCERTAIN/SKIPPED_BUDGET 등의 최종 결과를 다시 대기로 바꾸지 않습니다. 중간 실패는 모두 rollback합니다.

전역 보류 동안 관리·조회·인증 재설정·토큰 재발급·명시적 import는 허용하지만 신규 생성·새 답변 수락·작업 실행은 막습니다. 이미 수락한 동일 제출 키의 재전달은 기존 기록을 반환할 수 있습니다. import가 새 이벤트/replay 필요를 등록해도 새 작업 역시 같은 epoch의 BLOCKED_BY_RECOVERY로 남깁니다. 기동·lease 회수·job upsert·새 FULL 성공만으로 보류나 승인을 해제하지 않습니다.

이전 실행 결과는 token/lease뿐 아니라 준비 당시의 epoch와 현재 epoch도 같아야 반영할 수 있습니다. 기존 token이 새 복구 이후 업무 결과나 projection을 쓰지 못하게 합니다. 평상시 epoch가 없는 경우는 양쪽 모두 없는 경우만 일치로 취급합니다. 복원 준비의 실제 대상/서비스 중지 확인은 기존 운영 절차를 유지합니다.

#### 9.3.2 계획 조회와 명시적 재개

명령은 `python -m personal_learning_app.recovery resume-jobs --dry-run`과 `python -m personal_learning_app.recovery resume-jobs`입니다. 실행할 때는 기존 복원 도구가 출력한 **동일 격리 프로젝트의** `run --rm --no-deps app` 접두사를 적용해 실행합니다. 복구 HTTP API나 새 상시 서비스를 만들지 않습니다.

- dry-run은 일반 사용자·준비된 DB에서 읽기만 수행합니다. 현재 epoch, 작업 ID/종류, 이전/현재 상태, 재개/대기/종료 분류와 안전한 사유 코드를 반환합니다. scope의 READY·requires_new_revision 해제와 새 FULL 반영 여부, 문항·고정 입력·알고리즘 가용성·시도 상한·비용 차단을 점검하지만 상태·lease·시도·projection을 바꾸지 않습니다. 답변·근거 본문·토큰·키·SQL 원문은 출력하지 않습니다.
- 쓰기 명령은 일반 사용자의 대화형 TTY에서 계획을 표시하고 `RESUME` 확인을 받습니다. 관리자 비밀번호 재설정 완료 후 실행하도록 안내하며, 이 확인이 비밀번호 재설정을 대신하지 않습니다. 호출 당시 epoch를 고정하고 최종 트랜잭션에서 epoch·관련 head/등록 version·작업 상태·최종 결과·기존 시도를 다시 검사합니다. 변경됐으면 오래된 계획을 적용하지 않고 안전한 실패로 다시 조회하도록 안내합니다. dry-run 결과를 실행 권한이나 예약으로 사용하지 않습니다.
- 재검사를 통과한 상태 전이와 replay 등록, `recovery_required=false`를 한 트랜잭션으로 commit합니다. 실패하면 모두 rollback하고 전역 보류도 유지합니다. 통과하지 못한 개별 작업은 사유와 함께 BLOCKED_BY_RECOVERY로 남길 수 있으므로 일부 scope가 준비되지 않았다는 이유로 다른 준비된 작업까지 무기한 묶지 않습니다. 전역 보류가 풀린 뒤에도 미승인 작업은 실행기의 대상이 아닙니다.
- resume-jobs는 외부 LLM을 직접 호출하지 않습니다. 채점·replay가 QUEUED/RETRY_WAIT가 되면 commit 후 기존 실행기가 처리합니다. 생성은 아래 규칙에 따라 승인만 기록합니다. 기존의 다음 실행 시각을 앞당기지 않으며 남은 시도 수나 snapshot을 초기화하지 않습니다.

같은 epoch·같은 상태에서 반복 실행해도 승인 시각을 다시 찍거나 새 논리 요청/attempt를 만들지 않습니다. 동일 target의 replay 필요는 기존 유일성/병합 규칙으로 수렴합니다. 현재 복구 이력이 없으면 재개할 복원 작업이 없다고 반환하고 일반 최종 실패를 재시도하는 명령으로 사용하지 않습니다.

#### 9.3.3 작업 종류별 처리

| 대상 | 명시적 재개 시 처리 |
|---|---|
| 과거 날짜의 미완료 생성 | CANCELLED/EXPIRED로 마감하고 세션의 자정 종료 규칙을 적용합니다. 호출·공개·새 job 등록은 하지 않습니다. |
| 당일 미공개 생성, 원래 QUEUED/RUNNING/RETRY_WAIT | 현재 입력/근거와 남은 시도가 유효하면 같은 epoch의 recovery_approved_at을 한 번 기록하되 job은 BLOCKED_BY_RECOVERY로 유지합니다. 오늘 화면 GET은 다른 조건과 projection이 준비되면 RESUME를 반환하고, 실제 진입 POST에서만 원래 QUEUED/RETRY_WAIT의 재시도 일정을 되살립니다. 날짜·승인 epoch·유효성을 POST에서 다시 검사합니다. |
| 당일 생성, 원래 BLOCKED_BY_BUDGET | 복구 검사를 통과하면 생성 재개 승인을 기록하고 원래 BLOCKED_BY_BUDGET로 돌립니다. 예산 회복만으로 실행하지 않으며 기존 오늘 화면 GET/POST 재개 규칙을 따릅니다. |
| 아직 공개되지 않은 생성 draft의 근거 변경/시도 소진 | snapshot을 새 입력으로 바꾸지 않습니다. 안전한 잔여 슬롯의 부분 공개 가능성은 기존 생성 규칙으로 판정하되 실제 공개는 오늘 화면 POST 이후입니다. 전부 사용 불가/소진이면 기존 EMPTY/FAILED 종료 규칙으로 마감합니다. |
| 미완료 주관식 채점 | 관련 scope의 최신 FULL과 고정 문항/입력을 확인합니다. 영구 무효화가 없고 남은 시도·고정 설정이 유효하면 같은 작업을 QUEUED 또는 기존 시각의 RETRY_WAIT로 되돌립니다. 단순 시간 경과/근거 만료와 과거 점수 효력은 6.2의 규칙을 따릅니다. |
| 영구 무효화된 문항의 채점 / 남은 통신 시도 없음 | 기존 확정 결과가 있으면 그대로 보존합니다. 결과가 없으면 각각 INVALIDATED 또는 FAILED·score NULL로 마감하며 LLM 호출·새 채점 작업은 만들지 않습니다. |
| 오래된 target의 replay | 보류 중이던 실행은 CANCELLED/RECOVERY_SUPERSEDED 이력으로 남기고 현재 source version/head에 대한 replay 필요로 수렴시킵니다. 복원 후 전체 projection은 이 재계산의 성공 게시 전까지 복원 전 값을 최신으로 신뢰하지 않습니다. |
| 아직 최신 FULL 없음·입력/알고리즘 재현 불가·미확정 과금 | 안전한 사유를 표시하고 보류를 유지합니다. FULL 수입·설정 변경·월 변경만으로 자동 재개하지 않고 원인 해소 후 로컬 명령으로 재검사합니다. |
| 이미 공개/종료된 생성, 확정 채점·최종 미채점 | 새 생성·재채점을 하지 않습니다. 원래 상태·결과·학습 효력을 보존하고 지식 무효화에 따른 제외/replay만 적용합니다. |

로컬 재개 명령은 최소 하나의 최신 target replay 필요를 등록해 projection_rebuild_required 해제를 준비합니다. 새 이벤트가 없더라도 복원된 projection을 재검증하며, 이미 같은 epoch의 최신 replay가 등록/게시됐고 새 변화가 없으면 중복 작업을 만들지 않습니다. 새 FULL이 추가 반영되거나 source version이 바뀌면 게시 시 재검사해 최신 입력으로 다시 계산합니다. 보류된 개별 작업 때문에 전역 보류를 다시 자동 설정하지는 않으며 해당 작업은 명시적 재검사까지 그대로 둡니다.

실제 유료 호출을 도입하는 5단계에서는 호출 이력의 미확정 비용·기존 예약을 조회 조건에 연결해야 합니다. 백업 시점의 RUNNING 호출을 미실행/무료로 가정해 새 호출하지 않으며, 과금이 불확실한 작업은 정산 확인 전까지 보류합니다. 이때도 과거 snapshot·사용한 시도를 새 설정으로 덮어쓰지 않습니다.

알고리즘 구현/version·rubric·입력 snapshot이 없어 재현 불가능하면 `REQUIRES_REVIEW`로 보류하고 현재 수치에 임의 delta를 빼거나 0점으로 맞추지 않습니다. 5단계에서 실제 비용/실행 중 호출이 생기면 복원 후 미확정 과금의 취급을 별도로 확장해야 합니다. 4단계 복원 통과를 유료 호출 복구 완료로 표현하지 않습니다.

## 10. 트랜잭션과 잠금 순서

초기 구현은 정합성을 우선해 `learning_control` 단일 행 잠금으로 짧은 학습 쓰기를 직렬화하는 방식으로 확정했습니다. 답변 접수 순번 할당·채점 이벤트 등록·학습 상태 게시처럼 서로 영향을 주는 변경에 적용합니다. 의미상 필요 없는 범용 잠금 프레임워크·분산 잠금은 만들지 않습니다. 비용은 응답 등록·결과/상태 게시의 쓰기 처리량이며 외부 호출·replay CPU 시간에는 이 행을 잡지 않습니다.

통합 잠금 순서는 아래와 같이 적용합니다. 실제 연결 경로별 잠금 획득은 구현 시 기존 import·인증·복원 흐름과 대조해 검증하며, 잠금을 쪼개는 방식으로 임의 변경하지 않습니다.

```text
사용자 API: 관리자 → 세션
→ 필요한 Vault(안정 ID 순서)
→ 필요한 scope(별칭 순서)
→ learning_control
→ daily_session
→ job
→ item/response
→ 단위/Recipe 등 나머지 상태(안정 ID 순서)
```

내부 실행기의 결과 반영도 인증 행을 제외한 같은 업무 순서를 따릅니다. 작업 점유는 control → 세션(생성/채점) → job 순서로 처리하고 지식 잠금이 필요한 준비·게시는 점유 commit 뒤 별도 트랜잭션에서 실행합니다. 잠금을 잡은 job를 들고 Vault/학습 잠금을 기다리는 역순을 허용하지 않습니다. 기존 import의 Vault→scope 잠금 뒤에 학습 연결을 추가합니다. scope 변경·복원 준비도 같은 순서를 검토해야 합니다.

문항·결과 GET도 질문 snapshot과 현재 gate/내용 hash를 같은 일관된 읽기 snapshot에서 조합합니다. 여러 독립 SELECT의 이전 질문과 이후 근거를 섞지 않습니다. 읽기는 조회 시점의 유효성만 의미하며 전송 후에도 지식이 그대로라는 보장은 아니므로 새 제출/공개에서는 다시 검사합니다. 조회를 위해 무효화·replay·세션 종료를 쓰거나 외부 호출을 실행하지 않습니다.

후보를 미리 읽어 필요한 Vault/scope를 정할 수 있지만 lock 후 등록 version/head와 후보 조건을 다시 읽습니다. 지식과 학습 상태를 섞어 한 후보를 만들지 않습니다. 계획/공개/새 제출은 현재 gate·고정 hash를 같은 지식 잠금 아래 재검사합니다. 여러 Vault를 사용하는 요청은 모두 정렬하고, 작은 실행 준비/최종 반영 단위로 나눠 순서를 유지합니다.

API의 commit 직전에는 인증·현재 날짜·문항 상태를 다시 검사하고, 실행기의 commit 직전에는 token·DB 시각의 lease·업무 상태를 다시 검사합니다. 현재 `Database`의 짧은 statement timeout을 외부 timeout으로 대체하지 않습니다. 잠금 대기/DB 장애는 안전한 503으로 반환하고 기존 답변과 이력을 보존합니다.

## 11. API·화면 계약

아래 API는 모두 `/api/v1` 아래 JSON이며 3.22~3.25의 연결 범위에서 구현했습니다. 실제 제공자·유료 실행과 복원 명시적 재개는 후속 범위입니다. 관리자 세션만 허용하고 import 전용 Bearer는 거부합니다. 변경 요청에는 정확한 Origin·CSRF가 필요하며 모든 개인 데이터 응답은 `Cache-Control: no-store`입니다. 기존 인증/오류 처리와 strict 입력 검증을 재사용합니다.

| API | 응답과 부작용 |
|---|---|
| `GET /quiz/today` | 날짜·세션 요약·생성 상태/action/사유·학습 반영 상태. 읽기 전용 |
| `POST /quiz/today/generate` | 본문은 빈 객체. 최초/허용 재개 202, 기존 실행 202, 이미 공개/종료 200과 같은 세션/job. 조건 변경은 충돌/준비 불가 사유 |
| `GET /quiz/sessions/{id}` | 공개된 질문 DTO·수락 응답 유무·문항 availability·진행 상태. 정답/rubric 제외 |
| `POST /quiz/items/{id}/answers` | 멱등 수락과 채점/학습 처리 상태. 외부 채점 완료를 기다리지 않음 |
| `GET /quiz/items/{id}/result` | 제출 후에만 결과/피드백·원래 근거·현재 유효성. 미제출 409 RESULT_NOT_AVAILABLE, 무효 문항은 원문 정답/해설 대신 사유 |
| `GET /quiz/sessions/{id}/result` | 유효/무효/미채점 수, 채점 중/학습 계산 중 여부, 유효 채점만의 점수와 분모. 0분모는 NULL |
| `GET /quiz/history?limit=20&cursor=...` | 날짜·진행·공개 수·유효/미채점 수. 최대 100, 날짜/UUID keyset 정렬 |
| `GET /learning/summary` | 게시된 학습 상태 version, NEW/due/취약 단위·오개념 위험 요약. 계산 중이면 이전 게시 결과임을 표시 |

잘못된 입력/형식은 422, 요청 상한 초과 413, 알 수 없는 ID 404, 중복 키/이미 답함/과거 날짜/영구 무효·임시 차단 충돌은 구체 코드의 409입니다. 인증·CSRF/Origin·DB/schema 장애는 기존 401/403/503 계약을 유지합니다. 정책 미설정/예산 차단의 최종 HTTP 코드·필드명은 5단계 실행 계약과 일치시켜 구현 전에 고정하며 4단계에서 실제 유료 기능의 완료를 암시하지 않습니다.

화면은 `/today`, `/quiz/{session_id}`, `/quiz/{session_id}/result`, `/history`, `/learning`을 순차 추가합니다. 진행률과 채점/학습 처리 상태를 분리하고, 불확실·미채점·부분·0문항·일시 차단·전날 종료의 사유와 가능한 동작만 안내합니다. 임의 재생성/수동 재채점 버튼을 만들지 않습니다. 정답은 제출 뒤 접근성 있는 텍스트 피드백으로 표시하며 색만으로 정오를 구분하지 않습니다. 모바일 폭의 레이아웃과 키보드 입력·포커스/로딩 안내를 확인합니다.

## 12. 구현 PR 순서와 검증

각 PR은 관련 설계·코드·의미 있는 검증을 함께 포함하며 기능의 호출 흐름과 완료 기준으로 묶습니다. 남은 PR의 개수·포함 범위·선행 조건·추가 분할 기준은 [구현 계획의 남은 PR 계획](../implementation-plan.md#남은-구현의-pr-계획)에서 관리합니다. 아래 완료 이력과 남은 연결 순서를 구분하고, 이미 구현한 내부 기반을 새 PR로 다시 세지 않습니다.

### 완료한 정책·내부 기반

4-A의 주요 정책과 4-B·4-C-1~11·4-D-1~8·4-E-1~2·4-F-1~2·4-G-1~2를 연결하고 개발/테스트 대역 기반 4단계의 전체 루프를 검증했습니다. 실제 제공자·비용·모델 품질은 5단계, 실제 Vault와 전체 운영 실사용은 후속 범위입니다.

| 순서 | 목적·산출물 | 핵심 검증 |
|---|---|---|
| 4-A | 본 설계·검토할 수치/상태 확정 | 공통 정책·기존 코드·상태 표·사례 대조, 문서 링크 |
| 4-B-1 | 순수 계산 모델·versioned 파라미터·불변 입력 구현 | 점수/확신도/유효성 경계, 접수 순서·제외 재계산과 결정적 골든 사례 |
| 4-B-2 | LLM 요청/응답 검증 계약과 개발·테스트 대역 조립 구현 | 부분 출력 보존·rubric/불확실 채점·크기/형식 경계·실패/지연 대역과 운영 주입 거부 |
| 4-C-1 | Learning Unit·Recipe identity DB 모델·최소 등록/조회 구현 | migration/FK/UNIQUE/CHECK·동시 등록·rollback·import 변경/백업 복원 후 ID 보존 |
| 4-C-2 | 날짜별 세션·생성 작업·최소 전역 복구 상태 DB와 등록/조회 구현 | snapshot 보존·날짜 유일성·동시 등록/rollback·복원 보류와 FULL 우회 차단 |
| 4-C-3 | 고정 슬롯·비공개 문항·전체 Claim DB 저장과 최소 내부 함수 | 출처/원본 보존·동시 저장·실행 경계·rollback·import/복원 보존 |
| 4-C-4 | 답변 원본·확신도·접수 순번 DB와 내부 등록/조회 | 멱등 제출·당시 입력 보존·접수 순번 경쟁/rollback·복원 보존 |
| 4-C-5 | 주관식 답변·채점 작업 원자적 등록과 복원 보류 | 요청/원본 보존·멱등 등록·rollback·미완료/최종 작업 복원 |
| 4-C-6 | 불변 채점 결과 DB와 MCQ 답변/결과·주관식 결과/작업 종료 저장 | 미채점 NULL·결과 충돌·실행 소유권·rollback·무효화/복원 보존 |
| 4-C-7 | 학습 이벤트와 source version·재계산 필요 표시 | 결과/이벤트 원자성·효과 중복 방지·원래 입력/접수 순서·복원 경쟁 |
| 4-C-8 | replay 작업 원자적 등록·요청 병합·복원 보류 | 단일 미완료 작업·target/lease/backoff 보존·경쟁/rollback·복원 |
| 4-C-9 | 단위/Recipe projection 저장·최소 내부 조회/교체 | 값/identity 검증·전체 교체 rollback·source 대조·미게시 유지·백업/복원 |
| 4-C-10 | replay 점유·갱신/반납·일관된 입력 snapshot 확보 | 동시 점유·만료/오래된 token 거부·읽기 격리·원래 입력/제외 결합 |
| 4-C-11 | replay 계산·최종 게시 내부 서비스 | 연결 밖 계산·원본 version/지식 head/효력 대조·전체 게시 원자성·복원 보류 |
| 4-D-1 | 생성 작업 ID별 점유·갱신/반납·만료 회수 내부 제어 | 동시 점유·오래된 실행 거부·자정/만료·원본/초안/재시도 시각·복원 보류·전체 rollback |
| 4-D-2 | 생성 요청·슬롯별 품질 회차·호출 시도 영속화와 내부 기록 | 입력/ID·회수 후 한도·부분 성공·동시 등록·재전송/늦은 결과·migration/backup/rollback |
| 4-D-3 | 현재 출제 조건·대역 한 번 호출·비공개 초안 저장 내부 서비스 | 호출 전 commit/연결 반환·현재 모든 근거·재전송/취소/timeout·부분 성공·원자적 저장 |
| 4-D-4 | 원장 기반 재시도 판정·실패 슬롯 요청 등록·영속 예약 | 동일 입력/횟수·jitter/Retry-After·재시작/회수·소진 제외·동시 예약·rollback/복원 |
| 4-D-5 | 생성 결과 최종 마감·명시적 기한 종료 내부 처리 | 전체/부분/0문항·중복/30일·현재 전체 근거·동시 마감·rollback·원본/복원 보존 |
| 4-D-6 | 생성 결과 저장 전 품질 실패와 기존 재시도·마감 연결 | 중복/30일·성공 보존·실패 슬롯만 최대 3회·부분/0문항·확정 결과 불변 |
| 4-D-7 | 생성·replay 영속 실행기와 Compose 수명주기 | due 점유·연결 밖 호출/계산·회수/늦은 결과·기동의 신규 생성 금지·복원 보류 |
| 4-E-1 | import 의존 문항 무효화·학습 효과 제외·replay와 사용 게이트 | head/무효화 원자성·일시 차단 구분·전날 공개 세션 종료 선행·현재 게이트·원본/복원 보존 |
| 4-D-8 | 후보/Recipe 선정·Today GET/POST·안전한 문항 조회 | due/NEW/24시간·고정 선정 입력·세션/job 유일성·GET 무변경·정답 비노출·영구 근거 철회 시 부분/EMPTY 종료 |
| 4-E-2 | 주관식 채점 실행·제출/결과 API·학습 갱신·진행 관리 | 원본 우선·멱등 제출·미채점·지연 순서·자정/완료·실행 회수·replay/다음 선정 |
| 4-F-1 | Today·풀이·확신도 제출·결과 UI | 실제 진입만 POST·수락 불확실성/재전송·새로고침/두 탭·무효 결과 숨김·인증/오류·키보드/모바일 |
| 4-F-2 | 이력·게시된 학습 현황 API와 화면 | keyset 이동/재접속·읽기 무변경·미게시 값 숨김·인증·브라우저 |

### 복원과 전체 루프의 연결 결과

다음 표의 4-G-1~2를 구현·검증했습니다. 완료 범위와 후속 실제 LLM 작업은 구현 계획에서 관리합니다.

| 순서 | 목적·산출물 | 핵심 검증 |
|---|---|---|
| 4-G-1 | 복원 계획 조회·dry-run·명시적 재개 CLI | DB 무변경 조회·epoch/head 재검사·과거/최종 상태 보존·당일 생성은 POST 재개·rollback |
| 4-G-2 | 날짜·장애·복원을 포함한 전체 학습 루프 통합 검증 | 전날 종료/무효화 순서·DB/작업 중단·격리 복원·여러 날짜/다음 복습·브라우저 |

이미 구현한 내부 함수·모델을 재사용하고 같은 기능의 저장·서비스·API·화면을 필요한 검증과 함께 연결합니다. 실제 문항 공개와 답변 수락은 4-E-1의 import 무효화/현재 게이트·학습 효과 제외가 연결된 뒤에만 엽니다. 중간 PR에서 필수 보호가 완성되지 않으면 격리 fixture로 검증하며 실제 사용 경로는 비활성 상태로 유지합니다. 4단계 대역은 개발/테스트에만 사용하고 운영의 LLM/비용 게이트를 우회하지 않습니다.

### 공통 검증

실행 코드 검증은 기존 `bash scripts/check-runtime.sh`에 필요한 테스트를 추가해 수행합니다. 자동 테스트는 실제 Vault·LLM 키/유료 호출을 사용하지 않으며 운영 DB와 분리합니다. 스키마·백업 대상이 늘어나면 기존 전체 백업/복원 검증도 함께 확장합니다.

필수 통합 사례는 다음과 같습니다.

- 생성 POST 동시 요청, 세션만 있고 job 없음, 공개 후 반복 요청, 과거 job·품질/통신 소진을 새 ID로 우회하려는 요청.
- GET·focus·prefetch·폴링·기동이 새 생성/유료 호출을 시작하지 않으며 실제 오늘 화면 진입만 필요한 POST를 보냄.
- 같은 제출의 재전송·다른 payload/키·문항 version·자정 경계·인증 만료/로그아웃 경쟁. 실패 시 원본/효과 유실·중복 없음.
- 대역 호출 전 원본/시도 저장, 연결 반환, 실패/응답 유실·lease 회수 후 상한 유지와 늦은 결과 거부.
- A/B의 채점 완료 순서를 바꾸어도 최종 결과 일치, A 무효화 후 B의 expected 재계산, 이전 알고리즘/난도 유지, 재현 불가 보류.
- import 중 제출/채점/replay, 보정 Recipe를 공유하는 단위, replay 계산 중 새 이벤트·지식 head 변경과 게시 거부.
- 일시 SYNCING/BLOCKED·비활성/만료의 사용 중지와 과거 학습 보존, 영구 검증 철회·내용 변경·삭제의 원자적 무효화/제외.
- 0후보·0문항·부분 공개·전날 미제출·채점만 대기·미채점 완료·모든 문항 무효화의 UI/점수 분모 구분.
- 전날 A 제출·B 미제출 후 B 무효화에서 날짜 정리 선행/무효화 선행/기동 중단 뒤 GET만 조회의 판정이 모두 ABANDONED로 일치함. B가 자정 전에 무효화된 경우·정확히 자정 시각의 경계·뒤늦은 채점과 최초 무효화 시각 재기록 금지도 확인함.
- 복원 준비의 token/lease 무효화·전역 보류·기존 상태/시도/snapshot 보존과 반복 실행. 보류 중 새 import/replay가 실행을 우회하지 않고 기동·FULL 성공으로 자동 재개되지 않음을 확인함.
- dry-run 전후 DB 무변경, 계획 확인 뒤 epoch/head 변경·중간 실패의 전체 rollback, 일부 준비된 작업만 재개, 반복 재개에서 승인/시도/replay 중복 없음. 기존 최종 미채점과 미확정 비용 보류를 유지함.
- 과거 생성 종료·당일 생성 승인 뒤 오늘 화면 POST에서만 재개, 고정 snapshot과 Retry-After 유지, 채점 재개/무효 마감·최신 target replay와 새 복원 epoch 이후 오래된 결과의 거부를 확인함.

## 13. 구현 전 확정과 문서 경계

확정 정책은 [결정 상태 표](#1-결정-상태와-범위)를 기준으로 하며, 정확한 선정·난도 규칙은 [후보·Recipe·문항 검증](#5-후보recipe문항-검증), 계산식은 [기본 학습 계산과 복습 일정](#8-기본-학습-계산과-복습-일정), 잠금 경계는 [트랜잭션과 잠금 순서](#10-트랜잭션과-잠금-순서)를 따릅니다. 구현 PR에서 이유 없이 다른 수치나 상태를 적용하지 않습니다.

남은 기술 검토는 다음과 같습니다. 관련 구현 전에 초안과 기존 호출 흐름을 대조하고, 경계 사례·골든 입력/출력·동시성 검증으로 계약을 고정합니다. 이 검토로 확정된 범위·비용·사용자 동작을 바꿔야 하면 근거와 대안을 먼저 협의합니다.

| 항목 | 검토할 내용 |
|---|---|
| 후보 선정 | 동률 정렬·역할별 부족 시 처리와 24시간 노출은 3.22에서 구현했습니다. 실제 LLM 문제 품질 평가는 후속 범위입니다. |
| 상태·API | 생성/풀이/채점 상태·응답 명칭과 결과별 세부 전이 |
| 입력·출력 | 2.1의 LLM 계약·상한은 구현했습니다. HTTP 제출 크기·문항 fingerprint·공개 직전 현재 게이트 검사는 해당 서비스 구현 때 검증합니다. |
| 작업 실행 | timeout·lease·commit 여유 시간과 회수 경계 |
| 수치 재현 | 8.4의 v1 계약·골든 사례는 구현했습니다. 새 알고리즘을 도입할 때 이전 버전 보존과 별도 골든 사례를 확인합니다. |

5단계의 지원 모델·단가·실제 품질 평가·오류 분류·비용 미확정/월 경계 정산은 [LLM 실행 상세 설계](llm-execution.md)에서 검토합니다. 비용 차단과 재개 시 설정 snapshot을 바꾸지 않는 경계는 지금부터 유지합니다. 6단계는 기존 이력·무효화·replay 입력을 재사용하며 수정 승인 자체를 학습 성공으로 추가하지 않습니다.

이 문서는 구현한 순수 계산·LLM 계약과 후속 설계를 구분합니다. 계산·대역 단위 테스트를 학습 루프 E2E·실제 LLM·실제 Vault·운영/Windows 검증으로 취급하지 않으며, 학습 루프 전체 구현과 검증 후에만 4단계 완료로 기록합니다.
