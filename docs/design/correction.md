# 검토함과 정정 연동 설계

## 목적과 처리 순서

사용자가 검토함에서 어느 노트의 어떤 부분을 바꿀지 판단하고, 승인한 범위만 외부 실행자에게 전달하기 위한 계약입니다. 앱은 원문을 읽어 직접 고치거나 Agent를 기동하지 않습니다. [지식 가져오기](knowledge-sync.md)로 발견한 차단은 해당 이슈의 재검증과 앱 반영이 끝날 때까지 유지합니다.

1. Vault가 지식 FULL에 오류 의심 Claim과 `blocking_issue_refs`를 기록하고 수정 제안은 별도의 검토용 export로 발행합니다.
2. 관리자가 앱에 검토 파일 ID를 지정합니다. 앱은 등록된 scope에서 파일을 읽고 원문 범위·수정안·검증 근거·적용 조건을 보존합니다.
3. 사용자가 수정안을 승인하면 앱은 승인 내용을 고정한 요청을 한 건 저장합니다. 실행자가 없으면 **승인됨 · 적용 대기** 상태를 유지합니다. 보류하거나 이의를 제기해도 출제 차단은 유지됩니다.
4. 사용자가 Vault 작업을 실행하면 앱 소유 연동기가 승인된 요청을 전달합니다. Vault 실행자가 원본의 현재 hash를 확인하고 수정·Raw 발행·검증을 수행합니다.
5. 앱은 요청별 결과와 새 지식 revision을 각각 확인합니다. 정정 설명을 본 사용자가 변경된 Claim을 따로 학습 범위에 넣어야 합니다. 수정 승인은 숙련도와 학습 승인을 바꾸지 않습니다.

## 검토 파일과 지식 스냅샷

지식 FULL과 검토 파일은 서로 다른 ID와 이력을 가집니다. 예를 들어 `knowledge-r42`의 Claim `claim:cache`가 `issue:ttl`로 차단되면 `knowledge-review-17`은 최초 제안을, `knowledge-review-18`은 수정된 제안을 담을 수 있습니다. 검토 파일에서 사라진 이슈는 계속 보존합니다. FULL에서 차단 ID가 빠져도 자동으로 해결하지 않습니다.

검토 API는 관리자 세션으로만 허용합니다. 변경 요청에 Origin과 CSRF 검증을 적용하고 기존 지식 import 전용 Bearer 토큰에 조회·승인 권한을 부여하지 않습니다. 등록 export 밖의 경로, 임의 파일명, 실행할 명령 또는 노트 본문을 요청에서 받지 않습니다. 파일을 읽는 동안 DB 연결과 인증 잠금을 반환하고 반영 직전에 세션·scope 설정 버전·현재 지식을 재검사합니다.

앱은 최신 FULL이 준비된 활성 scope에서만 새 검토 자료를 받습니다. 각 Claim의 현재 내용 hash와 차단 이슈 ID를 확인합니다. 과거에 차단을 관측한 기록만으로는 승인할 수 없습니다. 검토 자료가 먼저 도착하거나 내용이 어긋나면 저장 없이 거절합니다. 해당 FULL을 반영한 뒤 검토 파일 가져오기를 다시 요청해야 합니다. 검토 파일의 실패는 기존 지식 가져오기 상태를 바꾸지 않습니다.

### 6-1 파일 형식

[검토 파일 계약](../../backend/src/personal_learning_app/review.py)은 파일 하나에 하나의 이슈와 제안 revision을 담습니다. 등록된 export 폴더 아래 `reviews/<manifest_id>.json`과 `reviews/<manifest_id>.meta.json`을 사용합니다. 메타데이터의 크기·SHA-256과 파일명, 경로 검사는 [지식 export](knowledge-sync.md)와 같습니다. 검토 파일은 지식 FULL과 분리된 ID 공간을 사용합니다. 이슈는 Vault 안에서 고유하며 다른 scope로 옮길 수 없습니다.

| 필드 | 규칙 |
|---|---|
| `schema_version`, `manifest_id`, `vault_id`, `scope_id` | 버전 1이며 파일의 ID와 등록 정보가 일치해야 합니다. |
| `issue_id`, `revision` | Vault의 이슈 ID와 양의 정수 수정안 버전입니다. 이미 반영한 파일 ID와 hash가 같으면 중복 추가하지 않습니다. 파일 ID 재사용에 다른 내용, 같은 버전의 다른 파일 또는 더 낮은 버전은 거절합니다. |
| `claims` | Claim ID와 내용 hash를 짝지어 1~64개 보냅니다. 모두 최신 FULL에 있으며 동일한 수정 대상 snapshot과 차단 이슈를 참조해야 합니다. |
| `explanation`, `version_scope`, `evidence` | 정정 이유와 적용 조건을 기록합니다. 근거 1~16건은 지식 export의 Evidence 구조입니다. |
| `patch` | `source_snapshot_id`, `expected_note_hash`, `start_byte`, `before`, `after`만 받습니다. snapshot에 기록된 `source_content_hash`와 노트 hash를 대조합니다. 원문과 교체 문구는 각각 1~8,192자이며 공백뿐이거나 같으면 거절합니다. |

`patch_hash`는 앱이 patch 객체를 키 오름차순으로 정렬하고 구분자에 공백을 넣지 않은 UTF-8 JSON으로 직렬화해 SHA-256으로 계산합니다. 비ASCII 문자를 그대로 유지합니다. 원본 파일 hash와 다릅니다. [합성 검증 사례](../../backend/tests/integration/test_review.py)의 `blocked`와 `proposal`은 서로 일치하는 FULL과 수정안 예입니다.

### 관리자 API

모든 경로의 접두사는 `/api/v1/knowledge`입니다. 아래 `{id}`는 앱이 이슈에 발급한 UUID입니다. Vault의 `issue_id`와 구분합니다.

| 요청 | 동작 |
|---|---|
| `POST /review-imports` | 본문은 `{"manifest_id":"knowledge-review-17"}`입니다. 최초 저장 201, 같은 파일 재수입 200입니다. 현재 지식이 일치하지 않으면 409 `REVIEW_SOURCE_CHANGED`입니다. |
| `GET /issues`, `GET /issues/{id}` | 목록은 선택적 `status` 필터를 받습니다. 상세는 최신 제안과 hash, 결정 이력을 제공합니다. |
| `POST /issues/{id}/decisions` | `expected_version`과 `action`이 필요합니다. `DISPUTE`에는 `reason`, `APPROVE`에는 `revision`, `patch_hash`, `expected_note_hash`를 함께 보냅니다. 현재 값과 다르면 409입니다. |
| `GET /corrections/{request_id}` | 승인한 revision의 교체 범위와 hash, 적용 대기 상태를 조회합니다. |

## 결정과 요청

검토 화면은 앱의 이슈 버전과 수정안 revision을 구분합니다. 사용자의 결정에는 본인이 본 이슈 버전이 필요합니다. 수정 승인은 제안 revision·patch hash·기대하는 Note hash도 대조합니다. 결정과 요청을 같은 트랜잭션에서 기록하며, 같은 제안에 대한 동시 승인은 요청을 한 건만 만듭니다. 승인 뒤 제안 변경이나 노트 변경을 감지해도 승인 범위를 자동 갱신하지 않습니다.

| 결정 | 기록 | 출제와 외부 작업 |
|---|---|---|
| 보류 | 이슈와 검토 이력을 유지합니다. | 차단을 유지하며 요청을 만들지 않습니다. |
| 이의 제기 | 근거나 적용 버전에 관한 의견을 보존합니다. | 재검증 전까지 계속 차단합니다. |
| 수정 승인 | 수정 범위, 원문과 변경문, 두 hash 및 제안 revision을 고정합니다. | `PENDING_EXECUTION` 한 건만 등록합니다. |

한 요청의 수정 대상은 노트 한 곳입니다. 노트 원본 UTF-8 바이트의 SHA-256을 `expected_note_hash`로 보존하고, 0부터 시작하는 UTF-8 바이트 위치와 원문·교체문을 함께 고정합니다. 줄바꿈과 공백을 정규화하지 않습니다. 실행자는 노트 전체 hash와 해당 위치의 원문 바이트가 모두 일치할 때만 그 한 곳을 교체합니다. 같은 문구가 여러 곳에 있어도 다른 위치를 검색해서 바꾸지 않습니다.

이슈는 `OPEN`으로 시작합니다. `DEFER`로 보류한 `DEFERRED`에서는 승인과 이의 제기가 가능합니다. `DISPUTE`로 이의를 제기한 `DISPUTED`는 새 제안이 올 때까지 차단을 유지합니다. 높은 revision을 수입하면 기존 결정과 제안을 보존하고 다시 `OPEN`으로 표시합니다. 승인된 `APPROVED`의 요청을 대기 중에 새 제안으로 교체할 수 없습니다. 결정과 새 제안은 각각 앱 버전을 1씩 올립니다. 승인 응답을 잃으면 이슈 상세의 결정 이력에서 기존 요청 ID를 확인합니다.

[DB 변경](../../backend/migrations/versions/0022_review_requests.py)은 이슈, 불변 수정안, 결정 이력을 구분합니다. 승인 결정 행에만 요청 UUID와 적용 상태를 저장하고, 외래 키로 승인한 원문과 수정안 revision을 고정합니다. 결정 시 기존 지식 잠금을 먼저 획득하고 이슈 행을 잠근 뒤 최신 차단과 내용을 재검사합니다. 결정 저장은 지식·학습 테이블을 수정하지 않습니다.

## 결과 수입과 학습 반영

[앱의 로컬 명령](../../backend/src/personal_learning_app/review_sync.py)으로 승인 요청을 내보내고 요청별 결과를 읽습니다. [운영 절차](../operations.md#정정-요청-전달과-결과-수입)에 따라 일반 사용자로 실행합니다. 화면과 정정 내용의 학습 편입은 후속 단계입니다.

### 6-2 전달 계약

`export`는 활성 상태로 최신 지식이 준비된 scope 하나를 지정합니다. JSON에는 버전 1, Vault·scope ID, 승인 시각과 요청 ID 순으로 정렬한 `requests`와 재전달을 보류한 `blocked_request_ids`가 들어갑니다. 내보내기는 상태를 변경하지 않습니다. 실행자는 노트별로 요청 순서를 지키며 요청 ID와 patch hash로 기존 처리 기록을 먼저 확인합니다.

- `PENDING_EXECUTION`, `FAILED_RETRYABLE` 중 현재 차단 이슈·원문·Claim 내용이 여전히 일치하는 요청만 보냅니다. 요청마다 `request_id`, `issue_id`, `revision`, `source_id`, `patch_hash`, `patch`, `claims`를 전달합니다. 변경된 자료에 의존하는 요청은 ID만 표시합니다. 이미 적용한 결과가 늦게 도착하면 별도 대조할 수 있습니다.
- Vault 실행자가 노트 ID를 경로로 해석하고 원문과 기대 hash를 대조합니다. 앱은 해당 노트를 직접 열거나 변경하지 않습니다. 외부 실행자의 중복 적용 방지와 실제 수정은 이 저장소의 자동 테스트로 보장할 수 없습니다.

### 결과 형식과 전이

결과는 파일 하나에 요청 한 건의 상태를 담습니다. 검토 파일과 같은 메타데이터·크기·경로 검증을 사용하며 등록 경로 아래 `results/`에서 읽습니다. 결과 파일마다 독립적인 트랜잭션을 사용합니다. 같은 파일 ID·hash는 현재 요청 상태를 반환합니다. 같은 ID의 다른 내용과 새 파일의 역순·중복 순번은 거부합니다. [합성 결과 예시](../../backend/tests/integration/test_corrections.py)의 `report`에서 실제 필드 구성을 확인할 수 있습니다.

| 필드 | 검증 |
|---|---|
| `schema_version`, `manifest_id`, `vault_id`, `scope_id` | 버전 1, 파일 ID, 등록된 Vault와 범위가 일치해야 합니다. |
| `request_id`, `sequence`, `patch_hash` | 승인된 요청 UUID, 요청 안에서 증가하는 양의 정수 순번, 승인한 수정안의 SHA-256입니다. |
| `status`, `observed_note_hash` | 실행 직전 확인한 노트 hash가 예상값과 다르면 `FAILED_CONFLICT`만 허용합니다. 일치하면 `APPLYING`, `FAILED_RETRYABLE`, `APPLIED`를 받습니다. |
| `applied` | `APPLIED`에만 필수입니다. 해당 범위의 `full_id`, `full_hash`, 새 `source_snapshot_id`, 변경 후의 `note_hash`, 원래 대상과 동일한 Claim ID 집합 및 새 내용 hash를 담은 `claims`가 필요합니다. |

`APPLIED`를 받으면 `SYNCING`으로 두고 적용 후 자료를 대조합니다. 결과가 먼저 도착하면 다음 FULL import의 같은 트랜잭션에서, FULL이 먼저 도착하면 결과 수입 트랜잭션에서 확인합니다. 승인 후 반영한 최신 FULL의 ID·파일 hash, 동일한 원본 ID의 더 높은 원문 revision과 변경 hash, 대상 Claim 전체의 내용·새 원문 연결·재검증 revision 증가·유효한 VERIFIED 근거·차단 ID 제거를 확인해야 `COMPLETED`와 `RESOLVED`가 됩니다. 새 FULL의 확인 자료가 필요하면 원문 변경 후 hash를 유지해 더 높은 순번의 적용 결과를 발행합니다. 적용 전 상태로 되돌리지 않습니다.

`FAILED_CONFLICT`는 해당 요청의 최종 상태이며 이슈는 `CONFLICT`입니다. 새 제안을 수입하고 다시 승인해야 합니다. 이미 완료된 요청도 새 결과로 변경할 수 없습니다. 서버에 남은 과거 차단 기록은 이 단계에서 지우지 않습니다. 학습 편입은 별도 승인과 최신 유효성 검사를 거쳐야 합니다.

승인된 요청을 같은 노트에 여러 건 전달할 수 있습니다. 예를 들어 두 요청 모두 원문 hash H1을 기대한다면, 앞 요청 적용 후 현재 hash가 H2로 바뀌었을 때 뒤 요청은 `FAILED_CONFLICT`입니다. 외부 실행자는 매 요청 적용 직전에 검사합니다. 변경을 자동으로 합치거나 H2를 승인한 것으로 간주하지 않습니다.

- 실행자는 요청 ID와 승인한 patch hash로 이전 결과를 조회합니다. 응답이 유실돼도 이미 적용한 내용을 다시 적용하지 않습니다. 다른 요청의 실패가 성공 이력을 취소하지 않습니다.
- 적용 확인과 재검증, 해당 지식 revision의 앱 반영은 각각 확인합니다. 결과가 먼저 오거나 FULL이 먼저 와도 양쪽 조건을 함께 충족할 때만 완료합니다. 늦게 도착한 과거 결과로 최신 상태를 되돌리지 않습니다.
- 지식 반영과 문항 무효화는 기존 import 트랜잭션과 잠금 순서를 따릅니다. 동시 채점은 원래 답변을 보존하며 무효화된 문항의 점수를 반영하지 않습니다. 이미 게시한 학습 효과는 기존 replay로 재계산합니다.
- 변경된 Claim의 학습 승인은 설명 확인과 현재 내용 hash에 연결합니다. 다른 버전에 승인을 승계하지 않습니다. 차단·근거·유효성 검사는 계속 적용합니다.
