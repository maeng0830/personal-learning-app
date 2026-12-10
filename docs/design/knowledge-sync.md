# 지식 가져오기 상세 설계

이 문서는 외부 Vault의 출제용 export를 `personal-learning-app`의 PostgreSQL로 가져오는 3단계 계약입니다. [아키텍처](../architecture.md)의 지식 소유권·학습 승인·출제 경계를 파일 형식, 관리자 API, DB 제약과 실패 처리로 구체화합니다. [구현 계획](../implementation-plan.md)에 따라 파서·저장·API와 복원 준비를 작은 변경으로 구현하며, 실제 Vault 호환성은 외부 연동 검증으로 구분합니다.

전체 흐름은 **관리자가 scope 등록 → Vault 측 지식 export 완성 → 앱 소유 연동 또는 관리자가 manifest ID로 요청 → 앱이 등록 폴더를 읽고 검증 → 전체 스냅샷 활성화 → 현재 출제 자격 조회**입니다. 파일 읽기·형식 검사는 앱이 수행하고 기술적 사실 검증과 원본 수정은 Vault 측 책임으로 유지합니다.

**작성일: 2026-11-29. 갱신일: 2026-12-06. 상태: 파일·스냅샷 검증, 지식 DB·원자적 반영과 관리자 세션 기반 scope 관리·가져오기·이력 조회 API를 구현했습니다.** 공유 가능한 가상 JSON으로 계약을 검증합니다. 현재 지식의 출제 게이트·관리자 자격 조회와 import 전용 토큰의 발급·폐기·scope 인증을 제공합니다. 복원 준비 명령으로 토큰 전체 폐기·scope 차단·진행 중 점유 초기화를 수행합니다. 4단계에서 새 head와 의존 문항 무효화·학습 효과 제외/replay 등록을 원자적으로 연결했습니다. 실제 Vault 호환성과 운영 배포는 별도 검증 대상입니다.

## 1. 결정과 적용 범위

| 구분 | v1 계약 |
|---|---|
| 기존 정책 | 요청은 manifest ID만 전달합니다. 등록된 export만 읽고 전체 검증 뒤 원자적으로 반영합니다. CLI subprocess·동일 서버 HTTP 재전송·스냅샷 업로드·LLM 호출은 하지 않습니다. |
| 등록 관리 결정 | 관리자 API와 DB로 관리합니다. 환경변수의 `KNOWLEDGE_EXPORT_DIR`은 고정된 파일 접근 경계이며 scope 추가를 위해 앱을 재시작하지 않습니다. |
| scope 중복 결정 | 같은 Vault 안에서 개념·Claim은 동시에 하나의 scope에만 소속됩니다. scope는 동기화 소유 경계이며 학습 주제·태그 분류와 구분합니다. |
| 실패 처리 결정 | 기존 지식·학습 이력을 보존하고 정상 동기화 전까지 해당 scope의 새 출제를 차단합니다. 실패한 스냅샷을 부분 활성화하지 않습니다. |
| 이번 문서의 기술 제안 | 식별자·필드·한도·테이블·응답과 import 점유 시간은 아래 v1 초안을 기준으로 검토합니다. 구현하지 않은 상태에서 확정된 실행 기능으로 표시하지 않습니다. |

범위는 등록 관리, 파일 접근, 전체 상태 스냅샷, import 이력, 근거 저장, 현재 출제 게이트와 import 전용 인증입니다. Vault Skills 구축·주장 사실 검증·원본 patch·퀴즈 생성·숙련도 계산은 포함하지 않습니다. 검토함 이슈·수정안·승인 요청·실행 결과의 완전한 전송 계약은 6단계에서 정의합니다.

## 2. 용어·식별자와 등록 경계

- `vault_id`: 지식 생산자를 식별하는 안정 ID입니다. 실제 호스트 경로나 Vault 폴더 이름과 구분합니다.
- `scope_id`: Vault가 정의한 완전한 출제용 지식 범위입니다. 의미가 달라지면 새 ID를 사용하며 범위를 조용히 축소하지 않습니다.
- `scope_key`: 앱 등록의 짧은 별칭입니다. `[a-z][a-z0-9_]{0,31}`이며 전역 유일·변경 불가입니다.
- `manifest_id`: `<scope_key>-<export_key>` 형식입니다. `export_key`는 `[a-z0-9][a-z0-9_-]{0,94}`이며 첫 `-`로 별칭을 구분합니다. 예: `knowledge-r42`. ID 전체는 최대 128자입니다. suffix에서 revision을 추측하지 않습니다.
- `export_revision`: `(vault_id, scope_id)` 안에서 증가하는 양의 64-bit 정수입니다. 순서는 파일 mtime·`generated_at`·ID 문자열로 정하지 않습니다.
- 개념·Claim·출처·검증·이슈 ID는 `[A-Za-z0-9][A-Za-z0-9:._-]{0,127}`의 대소문자를 구분하는 안정 ID입니다. 경로 rename만으로 ID를 바꾸지 않습니다.

scope 등록 예시는 다음과 같습니다. **scope 관리 API는 구현되어 있으며**, 현재 코드를 빌드·명시적으로 migration한 앱에서 관리자 세션으로 호출합니다. 등록 UI는 아직 제공하지 않습니다. 아래 인증값은 설명용 표기이며 실제 값은 로그·파일·채팅에 복사하지 않습니다.

```http
POST /api/v1/knowledge/scopes
Content-Type: application/json
Origin: http://localhost:18080
X-CSRF-Token: <관리자 세션의 CSRF 토큰>
```

```json
{
  "scope_key": "knowledge",
  "vault_id": "vault:demo",
  "scope_id": "scope:demo:states",
  "relative_dir": "spring-tx",
  "enabled": true
}
```

등록하면 `KNOWLEDGE_EXPORT_DIR/spring-tx/knowledge-r42.json`과 같은 디렉터리의 `knowledge-r42.meta.json`을 찾습니다. API가 `/home/...`, `C:\\...` 같은 호스트 경로를 받거나 export 마운트를 추가하지 않습니다. 호스트 경로 변경은 기존 Compose 설정으로 수행합니다.

`relative_dir`은 export root 아래 POSIX 상대 경로입니다. 절대 경로·빈 구성 요소·`.`·`..`·역슬래시·NUL을 거부하고 최대 512 코드 포인트·UTF-8 2048 bytes로 제한합니다. 등록 시 폴더가 아직 없어도 경로 형식을 등록할 수 있지만 실제 import에서는 모든 구성 요소를 다시 검사합니다. 앱이 폴더를 만들지 않습니다.

| API | 권한·변경 |
|---|---|
| `GET /api/v1/knowledge/scopes` | 관리자 세션만 허용합니다. 등록·현재 head·동기화 상태만 조회하며 import를 시작하지 않습니다. |
| `POST /api/v1/knowledge/scopes` | 관리자 세션·Origin·CSRF로 등록합니다. 별칭과 `(vault_id, scope_id)` 중복은 409입니다. 새 scope는 지식이 없어 출제되지 않습니다. |
| `PATCH /api/v1/knowledge/scopes/{scope_key}` | `expected_configuration_version`과 변경할 `enabled` 또는 `relative_dir`만 받습니다. stale version은 409입니다. Vault·scope ID·별칭은 바꾸지 않습니다. |

POST는 위 JSON에서 `enabled`를 생략하면 `true`로 등록하고 성공 시 `201`과 등록 객체를 반환합니다. PATCH는 변경할 필드 하나 이상이 필요하고 명시적 `null`을 거부하며, 성공 시 `200`과 최종 등록 객체를 반환합니다. 같은 값의 재설정은 설정 버전을 올리지 않습니다. 알 수 없는 필드·중복 JSON 키·타입 강제 변환을 거부하고 PATCH의 설정 버전은 양의 signed BIGINT로 제한합니다. 경로 검증은 기존 등록 모델과 내부 설정 변경 함수를 재사용합니다.

GET은 `{"scopes":[...]}` 형태로 `scope_key` 오름차순 목록을 반환합니다. 각 등록 객체에는 `scope_key`, `vault_id`, `scope_id`, `relative_dir`, `enabled`, `configuration_version`, `sync_state`, `requires_new_revision`, `last_error_code`, `head`가 있습니다. `head`는 아직 성공 반영이 없으면 `null`이며, 있으면 `import_id`, `manifest_id`, `export_revision`, `manifest_sha256`, UTC `applied_at`만 제공합니다. 점유 token·내부 복원 상태·관리자 인증 정보·지식 원문은 응답하지 않습니다.

세 API 모두 유효한 관리자 세션과 준비된 DB가 필요합니다. POST/PATCH는 정확히 하나의 Origin·CSRF 헤더와 JSON을 요구하며 저장과 같은 트랜잭션에서 인증을 다시 확인합니다. GET에는 Origin·CSRF를 요구하지 않으며 세션·설정·점유를 갱신하지 않습니다. Authorization만 보내면 `403 SCOPE_FORBIDDEN`, Cookie와 함께 보내면 `403 AMBIGUOUS_AUTH`로 거부합니다. 이 경계는 Bearer 토큰 발급 기능을 구현한 것이 아닙니다.

경로 변경은 scope를 비활성화한 뒤 수행하고 동기화 상태를 차단으로 바꿉니다. 재활성화 자체는 차단을 해제하지 않습니다. scope 비활성화는 즉시 새 출제 게이트를 닫으며 DB 지식·이력은 삭제하지 않습니다. 등록의 물리 삭제 API는 두지 않습니다. 4단계 이후에는 비활성화·경로 재지정도 문항의 현재 사용 가능 여부 검사와 같은 scope 잠금 경계를 사용해야 합니다.

등록을 바꾸어 지식 범위의 의미를 바꾸는 것은 허용하지 않습니다. 의미 변경은 새 `scope_id`와 새 별칭으로 등록합니다. 개념·Claim을 옮길 때는 이전 scope의 성공한 FULL 스냅샷에서 먼저 제외하고, 그 뒤 새 scope로 가져옵니다. 이전 scope를 비활성화했다는 이유만으로 소유권을 빼앗지 않습니다. 논리 ID·과거 버전·답변·학습 승인은 이동 중에도 보존합니다.

성공한 FULL에서 누락된 identity는 현재 소유 scope를 해제하고 마지막 버전·이력을 보존합니다. 스냅샷에 계속 포함된 `active=false`와 scope 비활성화는 소유권 해제가 아닙니다. 다른 scope로 이동한 뒤 이전 scope가 같은 ID를 다시 포함하면 소유권 충돌로 거부합니다.

## 3. 파일 게시·읽기와 두 종류의 hash

### 3.1 생산자와 앱 소유 adapter

Vault 측은 독립적인 지식 export까지 책임집니다. 앱 URL·관리자 쿠키·DB·전용 토큰을 범용 Wiki Skill에 요구하지 않습니다. 실제 export가 이 소비 형식과 다르면 앱 소유 adapter에서 변환하며 원본 ID·revision·원문 hash와 adapter 버전을 추적해야 합니다. 실제 Vault 형식이 아직 없으므로 현재 예시를 외부 프로젝트의 구현 완료로 간주하지 않습니다.

v1은 manifest와 본문 밖 metadata를 새 파일명으로 완성한 뒤 게시합니다. manifest를 먼저, metadata를 마지막 완료 표식으로 원자적으로 게시하고 기존 revision 파일은 덮어쓰지 않습니다. 준비 중 파일명은 최종 ID와 다르게 둡니다. 이 게시 규칙은 생산자/adapter의 계약이며 앱이 읽기 전용 export에 파일을 쓰거나 이름을 바꾸는 기능을 뜻하지 않습니다.

metadata는 다음 네 필드만 갖는 UTF-8 JSON입니다. 실제 값이 있는 [정상 metadata 예시](../examples/knowledge-sync/knowledge-r42.meta.json)를 함께 제공합니다.

| 필드 | 규칙 |
|---|---|
| `metadata_schema_version` | 정수 `1` |
| `manifest_id` | 요청 ID 및 본문의 ID와 정확히 일치 |
| `manifest_sha256` | 원본 manifest bytes의 SHA-256, 소문자 hex 64자 |
| `size_bytes` | 원본 manifest의 정확한 byte 수, 1~8,388,608 |

### 3.2 읽기 경계

1. 인증·허용 scope와 활성 등록을 확인하고 DB에서 해당 import의 점유를 확보합니다.
2. root와 하위 디렉터리를 descriptor 기준으로 열고, 각 구성 요소에 `O_DIRECTORY`·`O_NOFOLLOW`를 적용합니다. `Path.resolve()` 검사 뒤 일반 경로로 다시 여는 방식만으로 대체하지 않습니다.
3. metadata와 manifest는 root descriptor 아래에서 `O_NOFOLLOW`·`O_NONBLOCK`으로 열고 `fstat`으로 일반 파일인지 확인합니다. 내부·외부를 가리키는 symlink를 모두 거부합니다. FIFO·소켓·디바이스를 읽지 않습니다.
4. metadata는 8 KiB, manifest는 8 MiB 상한보다 1 byte까지만 읽어 초과를 판정합니다. 열린 descriptor에서 얻은 **동일 bytes**로 길이·원문 SHA-256·UTF-8·JSON·참조를 검사합니다. 검사 뒤 경로를 다시 열어 다른 내용을 DB에 반영하지 않습니다.
5. 파일 접근과 JSON 검사 중 DB 연결·인증 행 잠금을 붙잡지 않습니다. 최종 반영 트랜잭션에서 등록 버전과 인증·점유를 다시 확인합니다.

모든 파일 검사를 통과해도 기술적 정확성을 새로 검증한 것이 아닙니다. metadata hash는 파일 일관성 검사이며 전자서명이나 생산자 신원 인증이 아닙니다. export를 쓰는 로컬 생산자와 등록 권한은 신뢰 경계 안에 있습니다.

### 3.3 Claim 내용 hash

`claim_content_hash`는 Claim의 의미를 식별합니다. 원문 manifest hash와 달리 다음 세 필드만 정해진 JSON 표현으로 직렬화하여 SHA-256을 계산합니다.

```python
projection = {
    "concept_id": claim["concept_id"],
    "statement": claim["statement"],
    "qualifiers": claim["qualifiers"],
}
canonical = json.dumps(
    projection, ensure_ascii=False, sort_keys=True,
    separators=(",", ":"), allow_nan=False,
).encode("utf-8")
claim_content_hash = hashlib.sha256(canonical).hexdigest()
```

`qualifiers`의 키는 아래 고정된 ASCII 키이고 값은 문자열입니다. 숫자 실수·가변 키·배열 정렬 규칙을 포함하는 범용 canonical JSON 규약으로 확장하지 않습니다. 문자열을 trim·Unicode 정규화하지 않으며 줄바꿈·공백·적용 버전이 달라지면 hash도 달라집니다. `active`·검증 판정·학습 승인·이슈 참조는 내용 hash의 입력이 아니므로 내용이 같아도 출제 자격은 다시 검사합니다.

## 4. 스냅샷 스키마 v1

모든 객체의 미정의 필드·중복 JSON 키·중복 ID·NaN/Infinity·잘못된 UTF-8·lone surrogate를 거부합니다. 정수에 문자열·실수·boolean을 강제 변환하지 않습니다. 문자열은 NUL을 허용하지 않습니다. 본문 전체는 UTF-8 JSON 객체이며 BOM 없이 저장합니다. 미지원 `schema_version`을 추측하여 변환하지 않습니다.

모든 SHA-256 필드는 소문자 hex 64자입니다. revision은 양의 signed BIGINT 범위를 따르며 초기 미검증 revision의 `0`만 아래 예외로 허용합니다.

한 스냅샷의 개념·출처·Claim·중첩 근거를 합친 객체 수는 최대 10,000개입니다. 목록은 중복 없는 참조 집합으로 취급하되 원문 manifest hash 계산을 위해 정렬하거나 재직렬화하지 않습니다. 시각은 UTC의 `Z` 또는 `+00:00`이 있는 RFC 3339 문자열이며 DB에서는 `TIMESTAMPTZ`로 저장합니다. 미래의 검증 시각·만료가 검증 시각보다 이른 데이터는 거부합니다. `generated_at`은 진단 정보이며 revision 정렬을 대신하지 않습니다.

### 4.1 본문과 개념

| 필드 | 필수 규칙 |
|---|---|
| `schema_version` | 정수 `1` |
| `manifest_id`, `vault_id`, `scope_id` | 요청·등록과 일치하는 ID |
| `export_revision` | 1~9,223,372,036,854,775,807 정수 |
| `generated_at` | UTC 시각 |
| `sync_mode`, `complete` | 정확히 `"FULL"`, `true` |
| `concepts`, `source_snapshots`, `claims` | 배열. 빈 배열도 허용하되 서로의 참조는 유효해야 함 |

개념은 `concept_id`, `title`(1~256자), `domain`(1~128자), `learning_objectives`, `importance`를 갖습니다. 목표는 `RECALL`, `UNDERSTAND`, `COMPARE`, `APPLY`, `ANALYZE` 중 중복 없는 비어 있지 않은 목록, 중요도는 1~5 정수입니다. import가 Learning Unit 숙련도·복습 일정을 생성하거나 갱신하지 않습니다.

### 4.2 출처와 Claim

`source_snapshots`의 항목은 `source_snapshot_id`, `source_id`, 양의 정수 `source_revision`, `source_content_hash`, `source_path`를 갖습니다. `source_path`는 최대 1024자의 출처 표시용 문자열이며 앱이 해당 Note/Raw 파일을 열지 않습니다. 원본 전체가 없는 앱은 source hash의 형식·동일 snapshot ID의 불변성만 검사하며 전체 Raw를 재검증했다고 표시하지 않습니다.

| Claim 필드 | 규칙 |
|---|---|
| `claim_id`, `concept_id` | 안정 ID. 개념은 같은 스냅샷 안에 존재 |
| `statement` | 1~8192 코드 포인트. 공백뿐인 서술은 거부 |
| `qualifiers` | 정확히 `technology`, `version_scope`, `context` 문자열 키. 각 1~512자 |
| `claim_content_hash` | 위 projection을 재계산한 SHA-256과 일치 |
| `active` | boolean. 비활성 지식도 수입 가능 |
| `study` | 아래 학습 범위 객체 |
| `verification` | 아래 현재 검증 객체 |
| `blocking_issue_refs` | 차단 이슈 ID의 중복 없는 목록. 최대 64개 |

`study`는 `provenance`, `quiz_eligible` boolean, 그 선언이 적용되는 `claim_content_hash`, `source_snapshot_ids` 목록을 갖습니다. provenance는 `USER_AUTHORED`, `USER_APPROVED`, `AGENT_RESEARCHED`, `EXTERNAL_IMPORTED`만 허용합니다. 출처 목록은 최대 32개이고 모두 같은 스냅샷의 출처를 참조합니다. `USER_AUTHORED`는 출처가 반드시 있어야 합니다. 이전 내용 hash에 대한 학습 선언도 보존할 수 있지만 현재 내용에 대한 출제 자격으로 사용하지 않습니다.

`USER_APPROVED`는 Vault의 선언만으로 앱 소유 학습 승인을 만들지 않습니다. 앱의 승인 기록은 Claim 내용 hash에 연결하며 import가 생성·덮어쓰기·삭제하지 않습니다. 별도 승인 기능이 없는 3단계에서는 `USER_APPROVED` 지식을 저장하되 출제 게이트를 보류합니다. 6단계에서 승인 기능을 구현할 때 실제 기록과 연결합니다. 이 단계만을 위해 빈 승인 API·미사용 테이블을 미리 만들지 않습니다.

### 4.3 현재 검증과 근거

`verification`은 `record_id`, `revision`, `claim_content_hash`, `status`, `checked_at`, `valid_until`, `evidence`를 갖습니다.

- status는 `UNVERIFIED`, `VERIFIED`, `CONTRADICTED`, `NEEDS_REVIEW`, `OUTDATED`입니다. 각 Claim을 독립 판정합니다.
- 초기 미검증은 `revision=0`, `status=UNVERIFIED`, `record_id=null`, `checked_at=null`, `valid_until=null`, `evidence=[]`입니다. hash는 그 Claim 내용을 가리킵니다.
- 그 외에는 양의 revision·안정 record ID·검증 시각이 필요합니다. `valid_until`은 nullable이며 null은 자동 만료 시각을 선언하지 않았다는 뜻입니다. 상태·내용·차단 조건을 생략하는 영구 신뢰 표시는 아닙니다.
- `VERIFIED`는 현재 Claim hash와 일치해야 하며 비어 있지 않은 근거가 필요합니다. 이 조건을 어긴 `VERIFIED`는 단순 미검증으로 바꾸지 않고 스냅샷 오류로 거부합니다.
- 근거 항목은 `evidence_id`, `kind`, `reference`(1~2048자), `excerpt`(1~16384자)입니다. kind는 `OFFICIAL_DOCUMENT`, `SPECIFICATION`, `REPRODUCIBLE_TEST`, `OTHER`입니다. `VERIFIED`에는 앞의 세 종류 중 하나 이상이 있어야 합니다. 문서/명세 reference는 HTTPS URL, 테스트 reference는 추적 가능한 식별자입니다. 앱이 URL·명령을 실행하거나 근거를 자동 수집하지 않습니다.
- 모든 kind의 `reference`와 `excerpt`는 공백뿐인 값을 거부합니다. 일반 공백·탭·줄바꿈·Unicode 공백을 같은 기준으로 검사하며, 본문이 있는 값의 원래 공백을 trim·정규화하여 바꾸지 않습니다.
- 기존 Claim의 검증 revision은 감소하지 않습니다. 같은 검증 revision·record ID에 다른 내용/hash/판정/근거를 붙이면 충돌입니다. 내용이 바뀌면 검증 revision도 증가시킵니다. 검증 철회는 새 revision의 비허용 status로 전달하고 과거 기록을 삭제하지 않습니다.

null이 아닌 검증 record ID는 같은 Vault 안에서 한 Claim·revision에만 연결됩니다. 이후 import에서 같은 검증 기록을 재참조할 수는 있지만 다른 내용으로 갱신하지 않습니다.

근거가 최신 내용·버전·맥락을 뒷받침한다는 것은 Vault 검증자의 선언입니다. 앱은 참조·hash·현재 판정·유효 기간을 검사하며 자연어 의미를 독립적으로 검증하거나 LLM으로 재검증하지 않습니다.

`blocking_issue_refs`로 관측한 차단은 별도 보존합니다. 다음 지식 스냅샷에서 ID가 빠졌다는 이유로 해결 처리하지 않습니다. 3단계는 차단을 추가하고 출제에서 제외하며, 명시적 해결·이의 제기·수정 승인 상태는 6단계의 별도 이슈 계약으로 확장합니다. 이슈가 해결돼도 학습 승인이나 정정 요청 적용 완료를 자동으로 만들지 않습니다.

## 5. 인증과 API 응답

### 5.1 두 인증 경로

관리자 브라우저는 기존 세션·정확한 Origin·JSON·CSRF로 변경 API를 사용합니다. [실행·인증 설계](runtime-and-auth.md)의 **관리자 → 세션 → 업무 데이터** 잠금과 commit 직전 재검사를 그대로 적용합니다. JSON 읽기는 기존 4 KiB 제한·비밀값 비노출 규칙을 재사용합니다.

관리자 세션과 import 전용 Bearer 경로를 구현했습니다. Bearer는 가져오기 POST만 허용하며 scope 관리·이력·출제 자격 조회는 계속 관리자 세션만 받습니다. Cookie와 혼용해 관리자 인증을 우회할 수 없습니다.

앱 소유 바깥 연동은 import 전용 Bearer 토큰을 사용합니다. 토큰은 특정 등록 scope 집합에만 `POST /api/v1/knowledge/imports` 권한을 갖고, 등록 관리·지식 전체 조회·관리자 세션·퀴즈 API에는 사용할 수 없습니다.

- 32 random bytes 이상의 비밀값을 만들고 DB에는 SHA-256 digest만 저장합니다. 발급·폐기는 로컬 관리 명령으로 수행하며 비밀값은 소유자 전용 `0600` 파일로 한 번 저장합니다. 인자·API 응답·로그·브라우저 저장소에 원문을 넣지 않습니다.
- Cookie와 Authorization을 함께 보낸 요청은 거부합니다. Bearer 경로에서는 Origin이 있는 요청도 거부하고 CORS 예외를 추가하지 않습니다. Cookie 경로에서는 CSRF·Origin을 생략하지 않습니다.
- 관리자 미설정이면 발급하지 않습니다. 관리자 비밀번호 재설정은 기존 세션을 무효화하지만 별도 실행자 토큰을 암묵적으로 폐기하지 않습니다. 토큰은 별도 폐기하며 앱 재시작으로 재발급하지 않습니다.
- DB 복원은 별도의 보안 경계입니다. 백업 이후의 토큰 폐기·권한 축소가 되돌아갈 수 있으므로 복원된 실행자 토큰을 모두 폐기하고 필요한 권한만 재발급합니다. 비밀번호 재설정만으로 복원 후 접근을 재개하지 않습니다. 구체 순서는 아래 복원 계약을 따릅니다.
- 폐기는 실행자 행의 배타 잠금, import 최종 인증은 공유 잠금으로 동기화합니다. 폐기가 먼저 commit되면 이전에 파일을 읽던 요청도 지식을 반영하지 못합니다.

인증용 해시·토큰·Cookie·CSRF·전체 스냅샷·근거 본문·접속 URL 원문은 로그에 남기지 않습니다. 오류는 기존 `error.code`·정해진 안내·request ID로 반환하고 Pydantic 입력값·DB/파일 예외 원문을 노출하지 않습니다.

#### 로컬 토큰 관리 계약

`python -m personal_learning_app.import_tokens`는 `issue`, `list`, `revoke`를 제공합니다. 일반 OS 사용자·준비된 DB/schema가 필요하며 발급 시 관리자가 설정되어 있어야 합니다. 비밀번호 입력이 없는 파일 기반 명령이므로 TTY는 요구하지 않습니다. 이 명령은 설정 파일의 DB 자격을 가진 로컬 운영자용이며 HTTP 관리 API로 노출하지 않습니다.

- `issue --scope knowledge [--scope other] --output /private/vault.token`: 중복 없는 기존 scope를 하나 이상 지정합니다. 비활성 등록에도 권한을 미리 부여할 수 있지만 import 자체는 기존 enabled 검사를 통과해야 합니다. 비밀은 `pla_import_`와 32 random bytes의 URL-safe 인코딩으로 구성하고 UUID와 분리합니다. stdout에는 토큰 ID만 출력하며 파일에는 비밀 한 줄만 저장합니다.
- 출력은 절대 경로이고 부모 폴더는 이미 존재하는 실행 사용자 소유의 비공개 디렉터리여야 합니다. 부모 descriptor를 유지하고 symlink인 부모/기존 파일을 거부하며 `O_EXCL`·`O_NOFOLLOW`로 새 파일을 생성해 `0600`을 명시합니다. 원문은 다른 인자·응답·목록·DB·로그로 출력하지 않습니다.
- 토큰·scope 권한을 한 DB 트랜잭션에 넣고 파일과 부모 디렉터리를 fsync한 뒤 commit합니다. 일반 오류에서는 DB를 rollback하지만 생성한 파일도 경로로 자동 삭제하지 않습니다. inode 확인과 삭제 사이에 다른 프로세스가 파일을 교체할 수 있으므로 교체 파일을 지우지 않는 것을 우선합니다. 파일 시스템과 DB가 하나의 원자적 저장소는 아니므로 파일 쓰기 실패·강제 종료·commit 응답 유실 때 잔여 파일이나 사용 불가능/미사용 토큰 행이 남을 수 있습니다. 실패를 성공으로 표시하지 않으며 잔여 파일을 사용하지 않습니다. `list`로 확인 후 불필요한 ID를 폐기하고 운영자가 필요한 파일을 확인·정리한 다음 새 경로로 재발급합니다. 기존 파일을 덮어써 복구하지 않습니다.
- `list`: UUID·생성/폐기 UTC 시각·허용 scope 목록만 JSON으로 반환합니다. digest·비밀 원문은 반환하지 않습니다. `revoke TOKEN_ID`는 해당 행을 배타 잠금해 DB 시각으로 폐기합니다. 이미 폐기한 ID는 그대로 유지하고 성공으로 반환하며 없는 ID/잘못된 입력은 안전한 오류로 실패합니다. 폐기는 비밀 파일을 삭제하거나 다시 읽지 않습니다.
- 토큰에는 자동 만료·갱신을 추가하지 않고 명시적 폐기로 수명을 관리합니다. scope 집합은 발급 후 수정하지 않으며 권한을 바꾸려면 기존 토큰을 폐기하고 재발급합니다. 앱 재시작·관리자 비밀번호 재설정은 별도 토큰을 자동 생성/폐기하지 않습니다.

#### HTTP 인증 선택과 잠금

Authorization이 있으면 Cookie 헤더의 값·쿠키 이름과 관계없이 동시 사용을 `403 AMBIGUOUS_AUTH`로 거부합니다. Bearer는 정확히 가져오기 POST에만 허용하며 다른 지식 경로에서는 `403 SCOPE_FORBIDDEN`입니다. 가져오기 Bearer 경로에서는 빈 값이라도 Origin 헤더가 있으면 `403 ORIGIN_REJECTED`입니다. 단일 Authorization과 대소문자 무관 Bearer scheme을 요구하며 잘못된 형식·미등록/폐기 토큰은 `401 AUTH_REQUIRED`, 허용하지 않은 scope는 `403 SCOPE_FORBIDDEN`입니다. 권한은 manifest ID의 검증된 scope 별칭으로 검사하고 거부된 요청은 점유·파일 읽기를 시작하지 않습니다. Authorization이 없으면 기존 관리자 Origin·세션·CSRF 경로를 따릅니다.

Bearer의 시작/최종 트랜잭션 모두 관리자 존재 확인 → 토큰 공유 잠금 → scope 권한 검사를 거치고 commit 직전에도 같은 인증을 확인합니다. 파일 검사 중에는 연결·잠금을 반환합니다. 최종 반영의 뒤 잠금은 기존 Vault → scope → 개념/Claim 순서입니다. 폐기는 토큰 배타 잠금만 획득하며, 폐기가 먼저 commit되면 이전에 파일을 읽은 요청도 신규 지식을 저장하지 못합니다. 최종 반영이 먼저 공유 잠금을 얻으면 폐기는 그 commit까지 대기합니다. 인증 실패 시 먼저 영속화한 SYNCING 의도는 보존하며 실패 처리·점유 회수는 기존 규칙을 따릅니다.

복원 시 전체 토큰 폐기와 scope 차단은 아래 `personal_learning_app.recovery prepare-restore`로 수행합니다. 토큰별 `revoke` 반복이나 비밀번호 재설정만으로 복원 준비를 대신하지 않습니다.

### 5.2 import와 조회

가져오기 POST는 관리자 세션 또는 scope 권한이 있는 Bearer 토큰으로 호출합니다. 이력 GET은 관리자 세션만 허용합니다. 현재 코드를 빌드·migration한 앱에서 사용하며 가져오기 UI는 제공하지 않습니다. 자동 기동·설정 저장·GET 조회가 POST를 대신 실행하지 않습니다.

```http
POST /api/v1/knowledge/imports
Content-Type: application/json
Origin: http://localhost:18080
X-CSRF-Token: <관리자 세션의 CSRF 토큰>
```

```json
{"manifest_id":"knowledge-r42"}
```

새 반영은 commit 뒤 `201`·`APPLIED`, 중복은 `200`·`NOOP`입니다. 응답에는 `import_id` UUID, manifest ID/hash, Vault/scope ID, 반영한 export revision, commit 시점의 scope head, 추가/변경/비활성 수와 `follow_up_status`를 포함합니다. 전체 파일이나 토큰은 돌려주지 않습니다. 현재 `follow_up_status`는 단일 사용자 전역 학습 source/published version과 rebuild 필요를 기준으로, 계산 대기 중이면 `LEARNING_REPLAY_PENDING`, 대기가 없으면 `NOT_REQUIRED`입니다. 지식 반영 완료와 학습 계산 완료는 다릅니다. 이 값은 해당 import만의 고정 완료 이력이 아니라 조회 시점의 학습 상태이며, 이력 GET도 작업을 생성하지 않습니다.

응답 필드는 `import_id`, `outcome`, `scope_key`, `vault_id`, `scope_id`, `manifest_id`, `manifest_sha256`, `size_bytes`, `export_revision`, `schema_version`, `adapter_version`, UTC `generated_at`·`applied_at`, `head`, `sync_state`, `requires_new_revision`, `changes`, `follow_up_status`입니다. `head`는 scope 조회와 같은 요약 객체입니다. `changes`는 `concepts`·`claims`별 `added`·`changed`·`deactivated` 수이며, POST의 `NOOP`에서는 `{}`입니다. `NOOP`여도 신규 실패가 남은 scope의 동기화 차단은 유지될 수 있으므로 `sync_state`와 현재 head를 함께 확인합니다.

`GET /api/v1/knowledge/imports/{import_id}`와 `GET /api/v1/knowledge/scopes`는 관리자 세션의 읽기 전용 조회입니다. 파일 재검사·import·job 등록·LLM 호출을 수행하지 않습니다. 현재 head라는 응답도 이후 import가 commit되면 달라질 수 있습니다.

import 이력 GET은 성공한 불변 이력의 `outcome=APPLIED`와 원래 반영 당시의 `changes`를 반환합니다. 마지막 POST가 `NOOP`였더라도 기존 이력을 다시 적용했다는 뜻이 아닙니다. `head`·동기화 상태는 조회 시점 scope의 현재 값이며 과거 import를 조회해도 head를 되돌리지 않습니다. 존재하지 않는 UUID는 `404 IMPORT_NOT_FOUND`, 잘못된 UUID 형식은 입력값을 포함하지 않는 `422 INVALID_INPUT`입니다. 실패 요청마다 새 import 이력 행을 만들지는 않습니다.

| HTTP·코드 | 의미 |
|---|---|
| `401 AUTH_REQUIRED` | 유효한 관리자 세션 또는 실행자 토큰 없음 |
| `403 ORIGIN_REJECTED / CSRF_REJECTED / SCOPE_FORBIDDEN / AMBIGUOUS_AUTH` | 인증 경계 또는 scope 권한 위반 |
| `404 MANIFEST_NOT_FOUND / SCOPE_NOT_FOUND / IMPORT_NOT_FOUND` | 권한 확인 후 대상 없음 |
| `409 SCOPE_DISABLED / CONFIGURATION_CONFLICT` | 비활성 등록 또는 등록 버전 경쟁 |
| `409 IMPORT_IN_PROGRESS / IMPORT_REPLACED` | 해당 scope의 점유 중이거나 이전 실행이 반영 권한 상실 |
| `409 MANIFEST_CONFLICT / REVISION_CONFLICT / STALE_REVISION` | ID/hash 충돌·같은 revision 충돌·미처리 과거 스냅샷 |
| `409 SCOPE_OWNERSHIP_CONFLICT / VERIFICATION_CONFLICT` | 다른 scope의 개념/Claim 소유권 또는 검증 이력 충돌 |
| `413 INPUT_TOO_LARGE` | 요청·metadata·manifest·객체 수 한도 초과 |
| `415 JSON_REQUIRED` | API 요청의 media type 오류 |
| `422 INVALID_INPUT / EXPORT_INVALID / HASH_MISMATCH / UNSUPPORTED_SCHEMA` | 요청 필드·파일 형식·참조·완전성·hash 오류 |
| `503 DATABASE_UNAVAILABLE / SCHEMA_NOT_READY / IMPORT_UNAVAILABLE` | DB·스키마·상태 기록 실패. 성공 처리로 보고하지 않음 |

## 6. 영속 모델과 반영 트랜잭션

다음은 3단계의 영속 모델입니다. 실행자 토큰 관련 두 테이블을 제외한 지식 테이블 12개를 `0004_knowledge_storage` migration으로 구현했습니다. 기존 인증 모델과 같은 SQLAlchemy `Base`를 사용하며 앱 시작 시 자동 생성하지 않습니다.

| 모델 | 핵심 책임·제약 |
|---|---|
| `knowledge_vaults` | 안정 Vault ID와 같은 Vault 내 소유권 경쟁의 잠금 기준 |
| `knowledge_scopes` | 별칭·Vault/scope 쌍 각각 UNIQUE, 상대 폴더·enabled·configuration version·현재 import FK, 동기화 상태와 import 점유 token/만료 |
| `knowledge_imports` | 성공한 불변 스냅샷 이력. manifest ID 전역 UNIQUE, `(scope, export_revision)` UNIQUE, 원문 SHA-256·원문 크기·스키마/adapter 버전·생성/반영 시각 |
| `knowledge_concepts / knowledge_claims` | `(vault_id, 외부 ID)` UNIQUE인 안정 identity. 현재 소유 scope(nullable)와 현재/마지막 버전 FK·누락 비활성 상태. 소유 해제 뒤에도 물리 삭제하지 않음 |
| `knowledge_concept_versions / knowledge_claim_versions` | `(import_id, 외부 ID)` UNIQUE인 불변 버전. 현재 내용·학습 선언·검증 참조·근거를 보존해 과거 문항이 이후 현재 행 변경에 영향받지 않게 함 |
| `knowledge_source_snapshots` | `(vault_id, source_snapshot_id)` UNIQUE인 불변 출처 metadata. 동일 ID에 다른 hash/원본 revision/출처를 넣지 않음 |
| `knowledge_import_sources` | 각 FULL에 포함된 출처의 불변 관계. Claim 출처의 복합 FK가 동일 import·Vault의 출처만 가리키도록 제한 |
| `knowledge_claim_sources` | Claim 버전과 출처의 FK 관계. 스냅샷 밖·다른 Vault의 참조를 막음 |
| `knowledge_verifications` | Claim identity·검증 revision의 불변 기록과 record ID. 같은 revision의 다른 판정을 막고 근거 조각을 보존 |
| `knowledge_blocks` | 관측한 Claim/이슈 차단. 스냅샷 누락으로 해제하지 않음 |
| `knowledge_import_tokens / knowledge_import_token_scopes` | 0005 migration으로 토큰 UUID·UNIQUE digest·생성/폐기 시각과 토큰/scope FK를 저장합니다. 권한은 발급 시 고정하며 관리 API 권한은 포함하지 않습니다. |

원문 hash는 읽은 bytes의 값으로 보존합니다. DB에 보존한 정규화된 버전 데이터로 원문 JSON을 다시 만들어 같은 hash라고 주장하지 않습니다. 현재 출제에 필요한 지식·출처·검증·근거와 과거 버전은 DB 백업으로 복구할 수 있어야 합니다. export 파일 삭제를 DB 이력 삭제로 전파하지 않습니다.

버전의 전체 필드는 JSONB에 보존하고 identity·import·개념·검증 revision·출처 사이의 참조는 FK로 제한합니다. 학습목표·출처 ID·차단 참조·근거처럼 순서가 의미 없는 목록은 저장 시 정렬해 순서 변경만으로 불변 검증 충돌이나 내용 변경을 만들지 않습니다. 원문 hash는 이 정렬과 관계없이 원래 bytes 기준입니다. 현재 직접 export를 읽는 구현의 adapter 버전은 `direct-v1`입니다.

import·개념/Claim 버전·출처·FULL의 출처 관계·검증·Claim 출처 관계는 PostgreSQL trigger로 `UPDATE`와 `DELETE`를 거부합니다. scope head·현재 버전 포인터의 순환 FK는 테이블 생성 뒤 추가하지만 참조 검사를 지연하지 않습니다. 신규 identity를 비활성·현재 포인터 없음으로 만들고 불변 버전을 저장한 뒤 현재 포인터를 활성화합니다.

### 6.1 scope 점유와 동기화 차단

scope 상태는 `EMPTY`, `SYNCING`, `READY`, `BLOCKED`이며 enabled와 별개입니다. 새 등록은 `EMPTY`이고 새 출제는 `enabled && READY`일 때만 다음 Claim 게이트로 진행합니다.

`READY`는 동기화 완료만 뜻하며 학습 편입 승인·Claim의 사실 검증·출제 자격을 부여하지 않습니다. 현재 구현은 이 동기화 상태와 아래 출제 게이트를 함께 확인합니다. 실제 문항 생성/사용 시 재검사 연결은 4단계 범위입니다.

인증·등록 확인 후 짧은 트랜잭션에서 scope 행을 잠가 UUID 점유 token과 DB 시각 기준 30초 만료를 기록하고 `SYNCING`으로 commit합니다. **파일 읽기 전에 동기화 의도를 영속화**하여 프로세스 종료·DB 연결 단절 때도 기존 `READY`를 계속 신뢰하지 않게 합니다. 이 기록은 지식의 부분 활성화가 아닙니다. 유효한 점유가 있으면 새 요청은 `IMPORT_IN_PROGRESS`이며, 만료된 점유는 다음 명시적 요청이 새 token으로 회수합니다. 자동 스케줄러·상시 워커는 추가하지 않습니다.

점유에는 요청 manifest ID·직전 상태·`requires_new_revision`을 함께 보존합니다. 아직 성공 이력이 없는 ID를 시도할 때는 새 revision이 필요하다는 표시를 파일 읽기 전에 설정해, 읽는 중 종료된 요청을 기존 head의 NOOP로 우회하지 못하게 합니다. 정상 형식의 stale revision으로 판명되면 자기 점유 아래에서 직전 상태·표시로 복원할 수 있습니다. 만료된 점유를 회수할 때는 미완료 요청의 차단 표시를 계승하고 복원 기준 상태를 `BLOCKED`로 둡니다.

파일 검사는 DB 트랜잭션 밖에서 수행합니다. 최종 트랜잭션은 등록 버전·enabled·점유 token·만료·인증을 다시 검사합니다. 응답 구성과 최종 인증 검사 뒤에도 commit 직전에 DB 시각으로 요청 점유의 만료를 다시 확인합니다. 신규 반영과 NOOP 모두 이 시점에 만료됐다면 `409 IMPORT_REPLACED`로 전체 rollback하고 자기 점유만 실패 처리합니다. 이전 실행이 늦게 끝나도 새 점유자의 상태·head를 바꾸지 못하며, 실패 처리도 자기 token을 소유한 경우에만 수행합니다. 점유 시간 내 반영하지 못하면 기존 head·이력을 보존하고 `BLOCKED`를 유지합니다.

새 artifact 또는 현재 head의 파일 누락·hash/스키마/내용 오류는 `BLOCKED`로 끝내고 마지막 성공 head와 버전·학습 이력은 유지합니다. 인증 실패·알 수 없는 scope는 차단 상태를 쓰지 않습니다. 현재 head보다 오래된 성공 artifact의 재요청은 파일 오류가 있어도 현재 head의 무효 근거로 사용하지 않으며, 정상 형식의 stale revision과 함께 직전 상태를 보존합니다. 시작 전에 `BLOCKED`였다면 과거 요청이 그 차단을 해제하지도 않습니다.

새로운 성공 FULL 스냅샷은 `READY`를 회복합니다. 기존 head와 같은 artifact가 손상됐다가 복구된 경우에는 해당 head의 동일 ID/hash 재검증으로도 회복할 수 있습니다. 다만 미반영 신규 artifact의 실패가 남아 있거나 아래 DB 복원 후 재동기화가 필요하면 과거/현재 head 재전송만으로 우회하지 못하게 `requires_new_revision`을 보존하고, 더 높은 revision의 성공 반영으로 회복합니다. `NOOP`의 지식 무변경과 동기화 상태 회복은 구분하여 응답합니다.

DB 오류로 실패 상태를 마무리하지 못해도 먼저 기록한 `SYNCING` 의도는 남습니다. 점유 만료만으로 `READY`로 되돌리지 않습니다. 외부 호출자는 같은 ID를 재전달하거나 올바른 최신 스냅샷을 명시적으로 요청해야 합니다. 실패 기록은 안전한 오류 코드와 request ID로 연결하며 꺼진 앱에 대기 작업이 등록됐다고 표시하지 않습니다.

가져오기 API는 파일 검사 뒤 DB·schema 준비와 인증을 다시 확인합니다. 최종 인증·준비 검사에 실패하면 신규 지식을 반영하지 않고, 그 실패를 근거로 별도 차단 상태를 쓰지도 않습니다. 시작 트랜잭션에서 먼저 commit한 `SYNCING`과 점유는 남으며, 유효한 후속 요청이 만료된 점유를 회수해야 합니다. 이미 진행 중인 요청·초기 인증 실패·알 수 없는 scope는 새 점유를 만들지 않습니다. 파일/내용 오류·반영 충돌·예상하지 못한 처리 오류는 rollback 뒤 별도 트랜잭션으로 자기 점유만 마무리합니다. 실패 기록이 DB/schema 장애로 불가능하면 503을 반환하고 성공을 주장하지 않습니다.

### 6.2 성공 반영과 동시성

1. 같은 bytes로 검증한 모델을 준비하고 성공 반영 트랜잭션을 시작합니다.
2. 관리자 세션 또는 실행자 인증을 잠금 아래 재검사합니다. 뒤의 잠금 순서는 **Vault → scope → 정렬한 개념/Claim → 후속 업무 데이터**입니다. 같은 Vault 안의 import를 직렬화해 서로 다른 scope가 같은 신규 ID를 동시에 소유하지 못하게 합니다.
3. 등록 버전·점유를 재검사하고 ID/hash·revision·검증 이력·현재 소유권을 다시 판정합니다. 사전 SELECT만으로 유일성·동시성을 보장하지 않으며 UNIQUE/FK와 행 잠금을 함께 사용합니다.
4. 성공 import와 불변 버전·출처/검증을 저장하고 현재 포인터를 갱신합니다. FULL에서 빠진 개념·Claim은 **현재 소유 scope가 해당 scope인 행만** 비활성화하고 소유권을 해제합니다. 다른 scope와 앱 소유 이력을 변경하지 않습니다.
5. 관측한 차단을 반영하고 scope head·동기화 상태·점유 종료를 함께 commit합니다. 중간 예외는 신규 지식 반영 전체를 rollback합니다.

ID/hash로 이미 성공한 import임이 확인되면 현재 Claim의 검증 revision과 비교해 다시 적용하지 않고 `NOOP`로 반환합니다. 과거 스냅샷의 검증 판정·차단 목록·소유권을 현재 행에 다시 반영하지 않습니다.

4단계에서 기존 문항·응답과 연결했습니다. 새 head 활성화와 의존 문항 최초 무효화·응답 EXCLUDED·source version 증가·replay 등록은 같은 import 트랜잭션입니다. 관련 전날 공개 세션의 자정 미제출을 문항 무효화 전에 먼저 확정합니다. 원본 답변/점수는 보존하고 오래 걸리는 재계산은 기존 영속 실행기가 별도로 처리합니다. 중간 실패·lease 만료·최종 인증 실패는 head와 효력 변경을 함께 rollback합니다. NOOP·검증 회복으로 중복 제외하거나 무효 문항을 부활시키지 않습니다. 일시적 `BLOCKED`·비활성화·단순 근거 만료는 과거 학습 효과를 철회하지 않습니다. [현재 지식과 문항 효력](quiz-and-learning.md#321-import-의존-문항-무효화와-현재-사용-게이트의-구현-계약)을 따릅니다.

| 입력 상황 | 지식 반영 결과 |
|---|---|
| 처음 보는 ID, 현재보다 높은 revision, 전체 검증 성공 | 새 import·head 반영 |
| 이미 성공한 ID와 같은 hash | 기존 import ID의 `NOOP`. 과거 재요청이어도 head를 되돌리지 않음 |
| 같은 ID에 다른 hash | `MANIFEST_CONFLICT`. 유효한 신규 지식으로 취급하지 않음 |
| 같은 scope revision에 다른 ID/hash | `REVISION_CONFLICT`. 같은 hash여도 별도 ID 별칭을 만들지 않음 |
| 미처리 ID의 낮은 revision | `STALE_REVISION`. 현재 지식 유지 |
| 다른 scope가 현재 소유한 개념/Claim | `SCOPE_OWNERSHIP_CONFLICT`. 전체 실패. 이전 FULL 누락으로 소유권이 해제된 identity는 이력을 보존하며 편입 가능 |
| 완전한 빈 FULL | 그 scope의 기존 개념/Claim을 비활성화하고 새 head 반영. 학습·답변·승인·검증 이력은 보존 |
| 파일/검증/DB 변경 중 실패 | 신규 지식 부분 반영 없음. 필요한 동기화 차단은 별도 상태로 유지 |

### 6.3 DB 복원 후 보안 초기화와 재동기화

DB 백업은 생성 시점의 일관된 데이터이며 Vault의 현재 상태를 보증하지 않습니다. 예를 들어 r42에서 `VERIFIED`였던 Claim이 r43에서 검증 철회됐더라도 r42 백업을 복원하면 head와 `READY`가 함께 되살아날 수 있습니다. 실행자 토큰도 백업 뒤 폐기·축소한 권한이 복원되므로, 일반 재시작과 다른 준비 절차를 거칩니다.

`python -m personal_learning_app.recovery prepare-restore`는 준비된 최신 스키마에서 실행하는 로컬 복구 명령입니다. 일반 사용자·대화형 stdin/stderr TTY와 `RESTORE` 확인을 요구하고 인자·파이프·HTTP로 확인을 대신하지 않습니다. 관리자 미설정·등록 없음도 처리하므로 오래된 빈 DB의 migration 후에도 같은 절차를 적용합니다. [운영 문서](../operations.md)의 격리 프로젝트 명령을 따릅니다.

1. 웹 앱·작업 실행기를 시작하지 않은 복원 대상에서 호환되는 코드와 migration을 확인합니다. 원본 DB는 변경하지 않습니다.
2. 복구 준비 명령이 한 트랜잭션에서 **복원된 실행자 토큰 전체 폐기와 모든 scope의 `BLOCKED`·`requires_new_revision=true` 설정**을 수행합니다. 기존 폐기 이력은 보존하고 유효 토큰만 DB 시각으로 폐기합니다. enabled·기존 동기화 상태·성공 head 유무와 관계없이 모든 등록을 차단하고 `last_error_code=RESTORE_REQUIRED`로 표시합니다. import 점유 token·만료·manifest ID와 직전 상태/새 revision 필요 여부를 제거합니다. head·불변 버전·등록 경로·configuration version·enabled·앱 소유 이력·관리자 자격/세션·로그인 제한은 보존합니다. 실패하면 전부 rollback하고 앱을 시작하지 않습니다.
3. 기존 로컬 `reset-password`로 복원된 관리자 세션을 모두 무효화합니다. 이어 필요한 scope 권한만 새 실행자 토큰으로 발급하고 앱 소유 연동의 비공개 토큰 파일을 교체합니다. 예전 토큰 파일의 원문을 DB에 다시 등록하지 않습니다.
4. 관리자가 Vault 생산자 또는 앱 소유 adapter에서 **현재 전체 상태를 새 revision으로 export**했는지 확인합니다. revision은 복원 head뿐 아니라 생산자가 이미 게시한 revision보다 높게 발급하며, 내용 변화가 없어도 새 스냅샷을 게시합니다. 증가한 번호 자체를 최신 사실 검증의 증거로 취급하지 않습니다.
5. 차단 상태에서 앱의 import API를 사용해 해당 manifest ID를 명시적으로 가져옵니다. 각 scope는 복원 head보다 높은 FULL 스냅샷의 성공 commit으로만 차단을 해제합니다. 과거/동일 head의 `NOOP`, scope 재활성화, 앱 재시작은 해제 수단이 아닙니다. 최신 export를 확인할 수 없거나 import가 실패한 scope는 계속 차단합니다.

4단계에서는 같은 복원 준비 트랜잭션에서 전역 복구 보류와 미완료 생성·채점·replay 작업 보류도 적용합니다. 원래 입력·상태·다음 실행 시각을 보존하고 실행 token/lease를 해제합니다. 새 FULL은 scope 차단만 해제하며 전역 보류나 생성 작업을 재개하지 않습니다. 로컬 `resume-jobs --dry-run`으로 계획을 조회하고 대화형 `resume-jobs`에서 재검사·승인합니다. 당일 생성은 승인 후에도 오늘 화면 POST를 기다리며, 재현 불가 입력은 개별 보류합니다. 실제 제공자·비용 예약 미연결로 호출이 필요한 운영 작업은 `NOT_CONFIGURED`로 보류합니다. 자세한 조건과 사용법은 [학습 작업 복원 계약](quiz-and-learning.md#93-복원과-재현-불가)과 [운영 절차](../operations.md#학습-작업의-명시적-재개)를 따릅니다.

같은 내용의 새 FULL도 기존 학습 승인을 임의로 만들거나 학습 성공 이벤트를 발생시키지 않습니다. 4단계 이후의 문항 차단·후속 재계산은 기존 원자적 반영 계약을 함께 적용합니다. 복원된 전체 앱 데이터와 실제 Vault를 대조하는 최종 운영 검증은 7단계에서 다시 수행합니다.

복구 준비는 관리자 배타 잠금 → 유효 토큰 갱신 → 전체 scope 갱신 → 학습 전역 행 → 날짜별 세션 → 생성 작업 순서입니다. 발급·관리/가져오기 API의 관리자 공유 잠금과 순서를 맞춰 이미 최종 반영 중인 트랜잭션이 먼저 끝났다면 그 결과까지 차단합니다. 파일 검사 중인 이전 요청은 최종 토큰 인증 또는 점유 검사에서 거부되며 늦은 실패도 차단 상태를 덮어쓰지 못합니다. 이는 일반 앱을 실행한 채 복구해도 된다는 뜻은 아닙니다. 복원 대상에서 웹 앱·작업 실행기를 중지한 상태를 운영자가 확인해야 하며 이 CLI가 Docker 상태나 백업 여부를 자동 판별하지 않습니다.

stdout에는 폐기한 토큰 수·차단한 scope 수·새로 보류한 생성 작업 수와 다음 절차만 출력하고 토큰·digest·경로·SQL 예외 원문은 출력하지 않습니다. 이미 폐기한 토큰의 시각은 유지하며 재실행이 가능합니다. commit 응답 유실 등으로 완료 여부가 불분명하면 앱을 시작하지 말고 다시 실행해 확인합니다. 복구 명령 자체는 관리자 비밀번호 재설정·토큰 재발급·export 읽기·새 import·LLM 호출을 수행하지 않습니다.

## 7. 현재 출제 게이트

게이트는 저장한 `quiz_eligible` 하나로 결정하지 않습니다. 조회 시점의 DB 시각과 현재 scope/Claim 버전으로 다음을 모두 검사합니다.

1. scope가 enabled·`READY`이고 개념·Claim이 현재 FULL에 존재하며 active입니다. 요청한 학습목표도 개념의 `learning_objectives`에 포함되어야 합니다.
2. `study.quiz_eligible=true`이고 학습 선언의 hash가 현재 Claim hash와 같습니다. `USER_AUTHORED`이면 유효한 출처 참조가 있어야 하고 `USER_APPROVED`이면 같은 hash에 대한 앱 소유 승인이 추가로 있어야 합니다. 조사·외부 수입은 자동 편입하지 않습니다.
3. 현재 검증이 `VERIFIED`이고 hash·revision·record 참조가 유효하며 근거가 존재합니다. `valid_until`이 있으면 DB 시각보다 뒤여야 합니다.
4. 현재 export의 차단 참조와 보존 중인 미해결 차단이 모두 없어야 합니다. 앱 소유 이슈가 생기면 그 상태도 함께 검사합니다.

불허 사유는 `SCOPE_DISABLED`, `SYNC_NOT_READY`, `CLAIM_INACTIVE`, `OBJECTIVE_NOT_ALLOWED`, `NOT_STUDIED`, `STUDY_CONTENT_CHANGED`, `APPROVAL_REQUIRED`, `NOT_VERIFIED`, `EVIDENCE_EXPIRED`, `BLOCKING_ISSUE`처럼 결정적 코드로 설명합니다. 불허 지식도 검토·이력 확인을 위해 저장할 수 있지만 출제 후보에는 넣지 않습니다. 문항 생성 단계에서는 그 문항이 요구하는 모든 핵심 Claim에 이 게이트를 다시 적용합니다.

### 7.1 현재 자격의 관리자 조회

게이트는 [claim_eligibility](../../backend/src/personal_learning_app/knowledge_eligibility.py)에서 구현하고 관리자 세션의 다음 읽기 전용 API에 연결합니다.

```http
GET /api/v1/knowledge/scopes/knowledge/claims/claim:demo:ready-only/eligibility?objective=RECALL
```

`scope_key`는 등록 별칭, `claim_id`는 기존 안정 ID 형식입니다. query에는 `objective` 하나만 한 번 전달하고 RECALL·UNDERSTAND·COMPARE·APPLY·ANALYZE 중 하나여야 합니다. 다른 query·중복·누락·잘못된 ID/목표는 원문을 노출하지 않는 `422 INVALID_INPUT`입니다. 관리자 세션과 준비된 DB가 필요하며 Origin·CSRF는 요구하지 않고 Authorization을 거부합니다. 무효 세션은 `401 AUTH_REQUIRED`, 없는 등록은 `404 SCOPE_NOT_FOUND`, 해당 Vault에 없는 Claim은 `404 CLAIM_NOT_FOUND`입니다. 다른 scope로 이동했거나 현재 FULL에서 빠진 알려진 Claim은 404로 숨기지 않고 `CLAIM_INACTIVE`로 불허합니다.

성공 조회는 허용 여부와 관계없이 200이며 `Cache-Control: no-store`를 적용합니다. 응답은 다음 필드만 포함합니다.

| 필드 | 의미 |
|---|---|
| `scope_key`, `vault_id`, `claim_id`, `objective` | 조회 대상과 요청 목표 |
| `evaluated_at` | 같은 판정 SQL 문에서 읽은 DB 시각, UTC ISO 문자열 |
| `head_import_id` | 요청 scope의 현재 head UUID 또는 null |
| `claim_import_id`, `claim_content_hash`, `verification_revision` | 조회한 Claim의 현재 버전 식별자·hash·검증 revision. 아직 버전이 없으면 null |
| `eligible` | 검사한 모든 조건이 허용이면 true |
| `reasons` | 불허 코드 목록. 허용이면 빈 목록 |

불허 코드는 아래 순서로 중복 없이 반환합니다. 버전·개념이 없거나 저장한 모델이 유효하지 않으면 확인 가능한 단계까지만 판정하며 허용하지 않습니다.

| 순서·코드 | 불허 조건 |
|---|---|
| 1. `SCOPE_DISABLED` | 등록 비활성 |
| 2. `SYNC_NOT_READY` | READY가 아니거나 새 FULL이 필요함 |
| 3. `CLAIM_INACTIVE` | 개념/Claim 비활성·누락·다른 scope 소유이거나 현재 head와 버전 불일치 |
| 4. `KNOWLEDGE_INVALID` | 저장한 Claim/개념 모델 또는 ID·내용 hash 관계가 유효하지 않음 |
| 5. `OBJECTIVE_NOT_ALLOWED` | 개념에 요청 목표가 없음 |
| 6. `NOT_STUDIED` | quiz_eligible=false, 조사/외부 수입 provenance, 또는 USER_AUTHORED의 현재 import 출처 참조가 유효하지 않음 |
| 7. `STUDY_CONTENT_CHANGED` | 학습 선언의 hash가 현재 Claim 내용과 다름 |
| 8. `APPROVAL_REQUIRED` | USER_APPROVED이며 아직 앱 승인 기능이 없음. Vault 선언만으로 허용하지 않음 |
| 9. `NOT_VERIFIED` | 현재 VERIFIED·양의 revision·record·동일 hash·근거·시각·저장한 검증 참조 조건을 충족하지 못함 |
| 10. `EVIDENCE_EXPIRED` | valid_until이 DB 시각과 같거나 이전임 |
| 11. `BLOCKING_ISSUE` | 현재 스냅샷의 차단 참조 또는 보존된 차단이 존재함 |

### 7.2 조회 일관성과 후속 연결

인증 확인 뒤 단일 SELECT에서 scope·Claim/개념 identity와 불변 버전·검증 revision·출처·보존된 차단을 함께 읽습니다. 현재 포인터를 따르며 요청자가 과거 import를 선택할 수 없습니다. 여러 문장 사이에 import가 commit돼 서로 다른 FULL을 섞지 않습니다. 조회에는 업무 행 잠금을 걸지 않으므로 동시 import와 경합할 때 이전 또는 이후의 일관된 snapshot을 반환할 수 있습니다. `evaluated_at`은 조회 실행 시점이며 응답 전달 이후까지의 자격 보증은 아닙니다.

조회는 파일·import·job·유료 호출을 시작하지 않고 세션·동기화 상태·학습 승인·차단을 변경하지 않습니다. 검토용 결과를 저장해 출제 허가로 재사용하지 않습니다. 4단계의 문항 생성/사용은 해당 동작의 잠금·트랜잭션 경계에서 모든 핵심 Claim에 게이트를 다시 적용해야 합니다. 문항·승인·이슈 해결 테이블과 UI는 이번 단계에 추가하지 않습니다.

[출제 게이트 HTTP 테스트](../../backend/tests/integration/test_knowledge_eligibility.py)는 실제 파일과 PostgreSQL로 독립 조건·시각 경계·현재 head·내용 변경·scope 이동·동기화 중/실패·검증 철회·보존 차단과 읽기 전용 인증 경계를 검증합니다. 동시 import를 판정 SQL 직후 commit해도 결과가 서로 다른 FULL을 섞지 않는지 확인합니다.

## 8. 예시와 검증 계획

예시는 실제 기술 사실·개인 노트·학습 승인 자료가 아닌 가상 `FixtureEngine` 규칙입니다. 운영 DB에 자동 seed하지 않습니다. 해당 예시를 `VERIFIED`로 표기한 것은 형식 설명이며 실제 외부 지식 검증 완료를 뜻하지 않습니다.

- [정상 FULL: knowledge-r42.json](../examples/knowledge-sync/knowledge-r42.json), [원문 hash metadata](../examples/knowledge-sync/knowledge-r42.meta.json)
- [빈 FULL: knowledge-r43.json](../examples/knowledge-sync/knowledge-r43.json), [원문 hash metadata](../examples/knowledge-sync/knowledge-r43.meta.json)

예시 r42를 반영한 뒤 r43을 가져오면 Claim이 비활성화됩니다. 그 뒤 r42를 다시 가져오면 기존 r42 import를 반환하지만 r43 head와 비활성 상태를 유지합니다. 같은 r42의 공백만 바꿔도 원문 hash는 바뀌므로 동일 ID 충돌이며, Claim 내용 projection이 같다면 Claim hash 자체는 유지됩니다.

| 후속 검증 종류 | 반드시 확인할 조건 |
|---|---|
| 파서·hash | 정상/빈 FULL, UTF-8·JSON 중복 키·미지원 버전·엄격한 타입·상한·참조 누락, metadata/Claim hash 구분 |
| 파일 경계 | traversal·내부/외부 symlink·부모 교체·파일 교체·FIFO·크기 초과·부분 게시. 검증 bytes와 반영 데이터 일치 |
| 실제 PostgreSQL | 동일 ID 재전송·다른 hash·동일 revision 충돌·역순·동시 import, scope 간 소유권 경쟁·이동, 불변 검증/출처 기록·전체 rollback |
| 실패와 회수 | 파일 오류 뒤 새 출제 차단·원본 보존, 신규 실패를 과거 NOOP로 해제하지 않음, 점유 중 프로세스 종료·만료 회수·늦은 결과 fencing·설정 변경 경쟁 |
| 인증 | 관리자 Origin/CSRF·logout/reset 경쟁, Bearer의 허용 scope·폐기 경쟁·Cookie/Origin 혼용·관리 API 접근 거부·비밀값 비노출 |
| 복원 경계 | 백업 이후 폐기한 토큰의 복원 후 인증 거부·필요 권한 재발급, 모든 scope 차단·준비 실패 rollback, 과거/동일 head NOOP로 해제 불가·새 FULL 성공 후 해당 scope만 회복, r42 백업 이후 r43 검증 철회 반영 |
| 출제 자격 | 학습 여부와 사실 검증 분리, 내용 hash 변경·근거 만료·차단 누락 시 미해결 유지·scope 비활성화·USER_APPROVED 보류 |
| 외부 경계 | import/조회로 LLM·퀴즈 job을 시작하지 않음. 실제 Vault 파일 형식·폴더·생산자와의 호환성은 별도 검증 |

구현 순서는 **이 문서·예시 검토 → 파서와 파일 경계 → 등록/이력 모델·원자적 반영 → 인증·API와 출제 게이트 → 복원 준비**입니다. 각 변경에 실제 검증·운영 안내를 추가합니다. fixture 기반 앱 구현과 실제 Vault·운영 데이터의 연동 성공은 구분합니다.

## 9. 현재 구현과 후속 연결

현재 [스냅샷 파서](../../backend/src/personal_learning_app/knowledge.py), [파일 읽기](../../backend/src/personal_learning_app/knowledge_files.py), [영속 모델](../../backend/src/personal_learning_app/knowledge_models.py), [내부 등록·반영 함수](../../backend/src/personal_learning_app/knowledge_imports.py)를 구현했습니다. [migration](../../backend/migrations/versions/0004_knowledge_storage.py)은 현재 필요한 스키마·제약·불변 이력 trigger를 추가합니다. 인증/API를 연결할 호출자는 다음 순서로 조합해야 합니다.

```text
호출자의 짧은 Session.begin 트랜잭션
  → 관리자 인증 확인 → start_import: enabled·등록 확인, 점유 기록 → commit 직전 인증 재확인
  → commit하고 DB 연결 반환
DB 트랜잭션 밖
  → load_export(ticket의 scope·manifest ID·DB 기준 시각)
  → parse_export → ValidatedExport
호출자의 새 Session.begin 트랜잭션
  → DB/schema 준비·관리자 인증 재확인 → finish_import: 점유·충돌 재확인, 원자적 반영
  → commit 직전 인증 재확인 → DB 시각 기준 점유 만료 재확인
  → commit 뒤 성공 반환
파일/반영 오류 시 반영 트랜잭션 rollback
  → 별도 Session.begin에서 fail_import: 자기 점유일 때만 상태 마무리
```

내부 DB 함수는 호출자가 연 명시적 `Session.begin()`을 요구하며 직접 commit하지 않습니다. `finish_import`는 SAVEPOINT 안에서 반영하므로 호출자가 예외를 잡고 바깥 트랜잭션을 commit하더라도 신규 지식이 부분 저장되지 않습니다. 파일 검증 중에는 DB 연결을 보유하지 않으며 `start_import`가 반환한 DB 시각을 파서에 전달합니다. DB 시각 조회에서는 자동 flush를 막아 상태·점유 필드를 모두 정리하기 전에 중간 상태가 저장되지 않게 합니다.

`register_scope`·`update_scope`는 DB 등록·설정 버전 경쟁과 경로 변경 조건을 확인합니다. `start_import`·`finish_import`·`fail_import`는 점유·설정 버전·enabled·만료를 확인하고 오래된 결과가 새 상태를 덮어쓰지 못하게 합니다. 최종 반영은 같은 Vault의 행 잠금으로 소유권 경쟁을 직렬화하고 실패 시 기존 head·이력을 보존합니다. 차단 참조가 새 FULL에서 빠져도 관측한 차단은 유지합니다.

내부 함수들은 인증을 대신하지 않습니다. 현재 [scope API](../../backend/src/personal_learning_app/api/knowledge.py)가 `register_scope`·`update_scope`를 관리자 인증과 같은 명시적 트랜잭션에서 호출하며 변경 전·commit 직전에 인증과 CSRF를 확인합니다. API가 인증·DB 준비·입력 오류를 안전한 코드로 반환하고 `Cache-Control: no-store`를 적용합니다. 기존 로그아웃도 같은 인증 검증 함수를 사용하면서 세션 배타 잠금을 유지합니다.

현재 같은 API 모듈의 `create_import`가 이 흐름을 직접 조합합니다. 파일 검사 전후에 독립적인 Session을 사용하고 파일 검사 중에는 연결·인증 행 잠금을 유지하지 않습니다. 최종 인증 잠금은 업무 변경과 같은 바깥 트랜잭션에서 유지하며 관리자 → 세션 → Vault → scope → 개념/Claim 순서를 따릅니다. `get_import`는 DB 이력만 조회합니다. 파일 오류의 `ExportValidationError.code`와 내부 반영의 `KnowledgeImportError.code`를 안전한 HTTP 오류로 변환하고 원문·파일 경로·SQL 예외를 노출하지 않습니다. 실패 기록 자체가 불가능하면 먼저 commit한 `SYNCING` 의도를 보존합니다.

형식상 유효한 미검증·미학습·만료 지식도 이력으로 저장할 수 있습니다. `READY`를 출제 승인으로 취급하지 않으며 현재 출제 게이트는 관리자 조회에 연결했습니다. 실행자 토큰은 가져오기 POST에 연결했습니다. [로컬 복원 준비](../../backend/src/personal_learning_app/recovery.py)는 DB 자격을 가진 운영자가 앱 시작 전에 실행하며 문항 생성/사용 연결은 후속 범위입니다. 3단계에서 문항·작업·앱 소유 학습 승인 테이블과 빈 callback을 미리 추가하지 않았습니다. 4단계의 세션/생성 작업 저장과 복원 보류는 [퀴즈·학습 설계](quiz-and-learning.md#34-날짜별-세션생성-작업-저장의-구현-계약)를 따릅니다. 복원 준비의 HTTP API는 제공하지 않습니다.

[파서 테스트](../../backend/tests/test_knowledge.py)와 [파일 경계 테스트](../../backend/tests/test_knowledge_files.py)는 입력과 파일 접근 경계를 확인합니다. [PostgreSQL 영속화 테스트](../../backend/tests/integration/test_knowledge_storage.py)는 migration·기존 인증 보존·중복·역순·소유권 이동·동시 반영·불변 출처/검증·실패 rollback·만료 회수·늦은 결과·설정 변경 경쟁을 검증합니다. 예시 파일은 테스트 이미지에만 복사하고 runtime 이미지에는 포함하지 않습니다. 실제 실행 결과와 남은 범위는 [운영 문서](../operations.md)에 기록합니다.

[scope HTTP 테스트](../../backend/tests/integration/test_knowledge_scope_api.py)는 관리자 전용 접근·Origin/CSRF·입력/응답 경계·조회 무변경·현재 head 보존과 설정 버전 경쟁을 확인합니다. 실제 PostgreSQL에서 변경 트랜잭션이 로그아웃·재설정과 순서를 지키는지, commit 직전 만료·중간 DB 오류가 등록 전체를 취소하는지도 검증합니다.

[가져오기 HTTP 테스트](../../backend/tests/integration/test_knowledge_import_api.py)는 실제 파일과 PostgreSQL로 APPLIED/NOOP·빈 FULL·이력 조회·파일/내용 오류·충돌을 검증합니다. 파일 검사 중 연결 반환, 인증/설정 변경·점유 교체 뒤 늦은 결과 거부, 최종 인증 중 점유 만료의 신규 반영/NOOP 전체 rollback, 중간 DB 실패·실패 기록 불가·schema 재검사를 포함합니다. 관리자 로그인·오류 확인의 테스트 준비는 scope 테스트와 공유하고 각 테스트는 별도 임시 export 폴더를 사용합니다.

[복원 준비 테스트](../../backend/tests/integration/test_knowledge_recovery.py)는 모든 동기화 상태·비활성 등록 차단, 기존 head/버전/권한/인증 보존, 중간 오류·commit 실패의 전체 rollback, 반복 실행, 이전 점유·늦은 파일 결과와 최종 commit 경쟁을 확인합니다. 기존 head·과거 NOOP·stale revision·재활성화가 차단을 해제하지 못하고 새 토큰·더 높은 성공 FULL로만 회복되는 경로를 검사합니다. [전체 복원 검증](../../scripts/check-database-recovery.py)은 같은 가짜 데이터를 실제 custom dump로 복원하고 대화형 복구 준비·비밀번호 재설정·권한 재발급·재동기화를 검증합니다.

## 공식 기술 근거

- [Python 3.14 JSON](https://docs.python.org/3.14/library/json.html): 직렬화 옵션·중복 키/비표준 숫자 처리 방식을 구현할 때 확인합니다.
- [Pydantic strict mode](https://docs.pydantic.dev/latest/concepts/strict_mode/), [validators](https://docs.pydantic.dev/latest/concepts/validators/): 기존 의존성으로 필드 타입·제약과 스냅샷 내 관계를 검사합니다.
- [Python 3.14 파일 descriptor API](https://docs.python.org/3.14/library/os.html): `dir_fd`와 파일 열기 플래그의 Linux 동작을 사용합니다.
- [PostgreSQL 18 잠금](https://www.postgresql.org/docs/18/explicit-locking.html): 행 잠금 충돌과 일관된 잠금 순서를 근거로 삼습니다.

이 링크는 구현 수단의 근거이며, scope 소유권·학습 승인·파일 크기 같은 앱 정책은 이 문서의 명시적 계약입니다.
