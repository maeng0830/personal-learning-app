import { apiRequest, object, required } from './quiz-api'

export const issueLabels = {
  OPEN: '검토 대기', DEFERRED: '보류', DISPUTED: '이의 제기', APPROVED: '수정 승인',
  CONFLICT: '원문 충돌', RESOLVED: '정정 확인 완료',
}
export const requestLabels = {
  PENDING_EXECUTION: '실행 대기', APPLYING: '적용 중', SYNCING: '동기화·재검증 대기',
  FAILED_CONFLICT: '원문 충돌로 중단', FAILED_RETRYABLE: '적용 실패 · 재시도 가능',
  COMPLETED: '적용·재검증 완료',
}
export const actions = { APPROVE: '수정 승인', DISPUTE: '이의 제기', DEFER: '보류' }
export type Action = keyof typeof actions
export const knowledge = '/api/v1/knowledge'

function member<T extends object>(labels: T, key: unknown): key is keyof T {
  return typeof key === 'string' && Object.hasOwn(labels, key)
}
function uuid(id: unknown): id is string {
  return typeof id === 'string' && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id)
}
function revision(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}
function digest(value: unknown): value is string {
  return typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
}
function summary(row: Record<string, unknown>) {
  const { id, issue_id, scope_key, status } = row
  required(uuid(id) && typeof issue_id === 'string' && typeof scope_key === 'string'
    && member(issueLabels, status))
  return { id, issue_id, scope_key, status }
}

export function parseInbox(value: unknown) {
  required(object(value) && Array.isArray(value.issues))
  return value.issues.map((row: unknown) => {
    required(object(row))
    const { preview, request_status } = row
    required(typeof preview === 'string' && (request_status === null || member(requestLabels, request_status)))
    return { ...summary(row), preview, request_status, revision: revision(row.revision) ? row.revision : null }
  })
}

function decision(row: unknown) {
  required(object(row))
  const { version, revision: rev, action, reason, decided_at, request_status, request_id } = row
  required(revision(version) && revision(rev) && member(actions, action)
    && typeof decided_at === 'string' && Number.isFinite(Date.parse(decided_at))
    && (reason === null || typeof reason === 'string'))
  if (action === 'APPROVE') required(uuid(request_id) && member(requestLabels, request_status))
  else required(request_id === null && request_status === null)
  return { version, revision: rev, action, reason, decided_at, request_status, request_id }
}

function parseEvidence(evidence: unknown) {
  required(Array.isArray(evidence))
  return evidence.map((entry: unknown) => {
    required(object(entry))
    const { reference, excerpt, kind } = entry
    required(typeof reference === 'string' && typeof excerpt === 'string' && typeof kind === 'string')
    return { reference, excerpt, kind }
  })
}

export function parseIssue(value: unknown) {
  required(object(value))
  if (!revision(value.version) || !revision(value.revision)) {
    throw new Error('브라우저가 검토 버전을 정확히 표시할 수 없습니다. 관리자 API에서 원본 값을 확인해 주세요.')
  }
  const issue = { ...summary(value), version: value.version, revision: value.revision }
  const { source_id, related_item_count, patch_hash, proposal } = value
  required(typeof source_id === 'string' && typeof related_item_count === 'number'
    && Number.isSafeInteger(related_item_count) && related_item_count >= 0 && digest(patch_hash)
    && object(proposal) && proposal.issue_id === issue.issue_id && proposal.revision === issue.revision)
  const { explanation, version_scope, claims, patch, evidence } = proposal
  required(typeof explanation === 'string' && typeof version_scope === 'string'
    && object(claims) && Object.keys(claims).length > 0 && Object.values(claims).every(digest)
    && object(patch) && Array.isArray(evidence) && evidence.length > 0)
  const { source_snapshot_id, expected_note_hash, start_byte, before, after } = patch
  required(typeof source_snapshot_id === 'string' && digest(expected_note_hash)
    && typeof start_byte === 'number' && Number.isSafeInteger(start_byte) && start_byte >= 0
    && typeof before === 'string' && typeof after === 'string')
  const sources = parseEvidence(evidence)
  required(Array.isArray(value.decisions))
  const decisions = value.decisions.map(decision)
  const request = decisions.find(row => row.revision === issue.revision && row.action === 'APPROVE')
  return { ...issue, source_id, related_item_count, patch_hash, explanation, version_scope,
    claims: Object.keys(claims), source_snapshot_id, expected_note_hash, start_byte, before, after,
    sources, decisions, request_status: request?.request_status ?? null }
}
export type Issue = ReturnType<typeof parseIssue>

function post(path: string, csrf: string, body: object) {
  return apiRequest(knowledge + path, { method: 'POST', headers: {
    'Content-Type': 'application/json', 'X-CSRF-Token': csrf,
  }, body: JSON.stringify(body) })
}
export async function importReview(csrf: string, manifest_id: string) {
  const result = await post('/review-imports', csrf, { manifest_id })
  required(object(result) && uuid(result.id))
  return result.id
}
export async function decide(csrf: string, issue: Issue, action: Action, reason: string) {
  const details = action === 'APPROVE' ? {
    revision: issue.revision, expected_note_hash: issue.expected_note_hash, patch_hash: issue.patch_hash,
  } : action === 'DISPUTE' ? { reason } : {}
  const result = await post('/issues/' + issue.id + '/decisions', csrf,
    { expected_version: issue.version, action, ...details })
  required(object(result) && result.id === issue.id && result.version === issue.version + 1)
}

function content(value: unknown) {
  required(object(value))
  const { content_hash, concept_id, statement, qualifiers } = value
  required(digest(content_hash) && typeof concept_id === 'string' && typeof statement === 'string' && object(qualifiers))
  const { technology, version_scope, context } = qualifiers
  required(typeof technology === 'string' && typeof version_scope === 'string' && typeof context === 'string')
  return { content_hash, concept_id, statement, technology, version_scope, context }
}
export function parseStudy(value: unknown) {
  required(object(value))
  const { issue_version, import_id, claim_id, approved, reasons, other_blocks } = value
  required(revision(issue_version) && uuid(import_id) && typeof claim_id === 'string'
    && typeof approved === 'boolean' && typeof other_blocks === 'boolean'
    && Array.isArray(reasons) && reasons.every(reason => typeof reason === 'string'))
  const evidence = parseEvidence(value.evidence)
  required(reasons.length > 0 || evidence.length > 0)
  return { issue_version, import_id, claim_id, approved, other_blocks, reasons: reasons as string[],
    confirmed: content(value.confirmed), current: content(value.current), evidence }
}
export type Study = ReturnType<typeof parseStudy>
export async function approveStudy(path: string, csrf: string, study: Study) {
  const result = await post(path, csrf, {
    expected_version: study.issue_version, import_id: study.import_id,
    content_hash: study.current.content_hash, confirmed: true,
  })
  required(object(result) && result.approved === true)
}
