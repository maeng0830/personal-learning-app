export type QuizItem = {
  id: string; question_version: number; slot_no: number; format: 'MCQ' | 'SUBJECTIVE'
  answered: boolean; availability: string; reasons: string[]; question: string | null
  choices?: { choice_id: string; text: string }[]
}
export type QuizSession = {
  id: string; session_date: string; deadline_at: string; generation_status: string; progress: string
  planned_count: number; published_count: number; valid_count: number; answered_count: number
  pending_grading_count: number; ungraded_count: number; published_at: string | null
  items?: QuizItem[]
}
export type Today = {
  session_date: string; session: QuizSession | null; job: { id: string; status: string } | null
  generation_action: 'START' | 'RESUME' | 'NONE'; reason: string | null
  learning_state: { recovery_required: boolean; pending: boolean }
}
export type Answer = { format: 'MCQ'; choice_id: string } | { format: 'SUBJECTIVE'; text: string }
export type Submission = {
  submission_key: string; question_version: number; answer: Answer; confidence: number
}
export type Receipt = { response_id: string; grading_status: string; learning_status: string }
export type ItemResult = Receipt & {
  item_id: string; answer: Answer; confidence: number; availability: string; reasons: string[]
  score: number | null; max_score: number | null; feedback?: string; reason?: string | null
  answer_choice_number?: number; correct_choice_number?: number
  correct_choice_id?: string | null; explanation?: string
  rubric?: { example_answer: string; criteria: { criterion_id: string; description: string; points: number }[] }
  assessments?: { criterion_id: string; awarded_points: number; feedback: string }[]
  error_claims?: string[]
  claims?: { claim_id: string; statement: string; qualifiers: { technology: string; version_scope: string; context: string } }[]
}
export type SessionResult = QuizSession & {
  total_score: number | null; total_max_score: number | null; graded_count: number
  unanswered_count: number; learning_pending: boolean; recovery_required: boolean
}
export type QuizHistory = { items: QuizSession[]; next_cursor: string | null }
export type LearningUnitSummary = {
  vault_id: string; concept_id: string; objective: string; title: string; reasons: string[]
  theta: number | null; uncertainty: number | null; effective_answer_count: string
  next_review_at: string | null; high_confidence_error_count: number
}
export type LearningSummary = {
  as_of: string; source_version: string; published_source_version: string
  pending: boolean; recovery_required: boolean; projection_available: boolean; preview_limit: number
  counts: { studied: number; new: number; due: number; misconception: number; blocked_studied: number } | null
  new_units: LearningUnitSummary[]; due_units: LearningUnitSummary[]
  weakest_units: LearningUnitSummary[]; misconception_units: LearningUnitSummary[]
}

const reasons: Record<string, string> = {
  REVIEW_NOT_FOUND: '해당 이슈를 찾을 수 없습니다. 검토함 목록을 다시 확인해 주세요.',
  REVIEW_SOURCE_CHANGED: '최신 지식과 차단 이슈를 확인할 수 없습니다. 동기화와 복원 상태를 확인해 주세요.',
  REVIEW_CONFLICT: '검토 상태가 변경됐습니다. 최신 수정안과 결정 이력을 확인해 주세요.',
  MANIFEST_CONFLICT: '이미 다른 내용으로 등록한 파일 ID입니다.',
  REVISION_CONFLICT: '이미 등록된 버전과 같거나 더 오래된 수정안입니다.',
  SCOPE_DISABLED: '비활성화된 지식 범위입니다.',
  SCOPE_NOT_FOUND: '등록된 지식 범위를 찾지 못했습니다.',
  CONFIGURATION_CONFLICT: '다른 화면에서 먼저 저장했습니다. 입력을 확인한 후 최신 설정을 불러와 주세요.',
  SYNC_BUSY: '모델 목록을 갱신 중입니다. 완료 후 다시 저장하세요.',
  MODEL_UNAVAILABLE: '목록이 바뀌었습니다. 최신 설정을 불러와 모델을 확인하세요.',
  PRICE_UNAVAILABLE: '등록 단가를 확인할 수 없습니다. 사용 가능한 모델을 다시 확인해 주세요.',
  KEY_UNAVAILABLE: '서버의 OpenAI 키 설정을 확인해 주세요.',
  NOT_CONFIGURED: '문제 생성과 채점 설정이 아직 준비되지 않았습니다.',
  COST_RECONCILIATION_REQUIRED: '비용 대조가 필요해 새 호출을 보류합니다. LLM 설정에서 확인해 주세요.',
  INPUT_COUNT_FAILED: '입력 토큰 수를 확인할 수 없어 처리를 종료했습니다.',
  BUDGET_UNAVAILABLE: '이번 달에 사용할 수 있는 채점·생성 예산이 부족합니다.',
  NO_ELIGIBLE_UNITS: '현재 출제할 수 있는 검증된 학습 내용이 없습니다.',
  LEARNING_STATE_PENDING: '학습 상태를 계산하고 있습니다. 완료 후 오늘 화면을 다시 열어 주세요.',
  RECOVERY_REQUIRED: '복원한 데이터의 확인이 필요합니다. 현재 조회만 할 수 있습니다.',
  RECOVERY_APPROVAL_REQUIRED: '복원 작업의 재개 확인을 기다리고 있습니다.',
  GENERATION_KNOWLEDGE_PENDING: '학습 근거를 확인하는 동안 문제 준비를 잠시 멈췄습니다.',
  ITEM_KNOWLEDGE_PENDING: '학습 근거를 확인하는 동안 새 답변을 받지 않습니다.',
  KNOWLEDGE_CHANGED: '학습 근거가 바뀌어 사용할 수 있는 문항만 남깁니다.',
  ITEM_INVALIDATED: '학습 근거가 바뀌어 이 문항은 제외됐습니다.',
  DATE_CHANGED: '날짜가 바뀌었습니다. 오늘 화면을 다시 열어 주세요.',
  SESSION_CLOSED: '이 학습은 종료되어 새 답변을 받지 않습니다.',
  GENERATION_DEADLINE: '오늘 문제를 준비할 시간이 부족합니다.',
  GENERATION_EXHAUSTED: '출제 시도를 모두 마쳤습니다. 오늘은 추가 출제하지 않습니다.',
  ATTEMPTS_EXHAUSTED: '채점 시도를 모두 사용해 점수를 확정하지 못했습니다.',
  INVALID_OUTPUT: '채점 응답의 형식이나 점수 규칙이 맞지 않아 미채점으로 마쳤습니다.',
  PERMANENT_ERROR: '채점을 완료하지 못했습니다. 답변은 보존되어 있습니다.',
  SUBMISSION_CONFLICT: '이미 저장된 답변을 확인하고 있습니다.',
  ALREADY_ANSWERED: '다른 화면에서 먼저 저장된 답변을 확인하고 있습니다.',
  RESULT_NOT_AVAILABLE: '저장된 답변을 아직 확인하지 못했습니다.',
  AUTH_REQUIRED: '로그인이 만료됐습니다. 다시 로그인해 주세요.',
  COMPLETED: '', COMPLETED_WITH_UNGRADED: '', ALL_ANSWERED: '', NO_VALID_ITEMS: '', DATE_EXPIRED: '',
}
export function reasonText(code: string | null | undefined): string {
  return code ? reasons[code] ?? '현재 진행할 수 없는 상태입니다. 잠시 후 다시 확인해 주세요.' : ''
}
const statuses: Record<string, string> = {
  PLANNED: '문제 준비 중', READY: '풀이 준비 완료', IN_PROGRESS: '풀이 중',
  WAITING_FOR_GRADING: '채점 중', COMPLETED: '학습 완료',
  COMPLETED_WITH_UNGRADED: '미채점 문항을 포함해 종료', NO_VALID_ITEMS: '풀 수 있는 문항 없음',
  FAILED: '점수를 확정하지 못함', ABANDONED: '날짜가 바뀌어 종료',
  PENDING: '처리 중', PENDING_GRADING: '채점 대기', RETRY_WAIT: '채점 재시도 대기',
  BLOCKED_BY_RECOVERY: '복원 확인 대기', GRADED: '채점 완료', UNCERTAIN: '채점 불확실',
  SKIPPED_BUDGET: '예산 부족으로 미채점', INVALIDATED: '제외된 문항',
  APPLIED: '학습 반영 완료', NOT_APPLICABLE: '학습 계산에 포함하지 않음',
  EXCLUDED: '학습 효과 제외', RECOVERY_REQUIRED: '복원 확인 대기',
}
export function statusText(value: string): string { return statuses[value] ?? '상태 확인 중' }

export function forbiddenMessage(code: string) {
  if (code === 'ORIGIN_REJECTED') return '앱을 연 주소를 확인해 주세요. 설치할 때 지정한 주소와 포트 번호가 모두 같아야 합니다.'
  if (code === 'CSRF_REJECTED') return '로그인 상태를 다시 확인해야 합니다. 입력한 내용을 따로 보관한 뒤 새로고침해 주세요.'
  return '이 요청은 허용되지 않았습니다. 접근 권한을 확인해 주세요.'
}

export function errorCode(value: unknown) {
  return object(value) && object(value.error) && typeof value.error.code === 'string' ? value.error.code : ''
}

export class QuizRequestError extends Error {
  readonly status: number
  readonly code: string
  constructor(status: number, code: string) {
    super(status === 401 ? reasonText('AUTH_REQUIRED')
      : status === 403 ? forbiddenMessage(code)
      : status === 422 ? code === 'INVALID_ANSWER' ? '답변과 확신도 입력을 확인해 주세요.' : '요청 내용을 확인해 주세요.'
      : status >= 500 ? '서버 연결을 확인하지 못했습니다. 입력은 이 화면에 보존합니다.'
      : reasonText(code))
    this.status = status
    this.code = code
  }
}

export async function apiRequest(path: string, options: RequestInit = {}): Promise<unknown> {
  const timeout = AbortSignal.timeout(10_000)
  let response: Response
  try {
    response = await fetch(path, {
      ...options, credentials: 'same-origin', cache: 'no-store',
      signal: options.signal ? AbortSignal.any([options.signal, timeout]) : timeout,
    })
  } catch {
    throw new Error('연결을 확인하지 못했습니다. 입력을 유지한 채 저장 상태를 다시 확인해 주세요.')
  }
  const value: unknown = await response.json()
  if (!response.ok) throw new QuizRequestError(response.status, errorCode(value))
  return value
}
export function postQuiz(path: string, csrf: string, body: object) {
  return apiRequest(`/api/v1/quiz${path}`, { method: 'POST', headers: {
    'Content-Type': 'application/json', 'X-CSRF-Token': csrf,
  }, body: JSON.stringify(body) })
}
export function object(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
export function required(condition: boolean): asserts condition {
  if (!condition) throw new Error('응답 형식을 확인하지 못했습니다. 다시 조회해 주세요.')
}
function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every(item => typeof item === 'string')
}
function nullableScore(value: unknown) { return value === null || (Number.isInteger(value) && Number(value) >= 0) }
export function parseSession(value: unknown): QuizSession {
  required(object(value))
  for (const key of ['id', 'session_date', 'deadline_at', 'generation_status', 'progress']) required(typeof value[key] === 'string')
  required(Number.isFinite(Date.parse(String(value.deadline_at))))
  for (const key of ['planned_count', 'published_count', 'valid_count', 'answered_count', 'pending_grading_count', 'ungraded_count']) {
    required(Number.isInteger(value[key]) && Number(value[key]) >= 0)
  }
  required(value.published_at === null || typeof value.published_at === 'string')
  if (value.items !== undefined) {
    required(Array.isArray(value.items))
    for (const item of value.items) {
      required(object(item) && typeof item.id === 'string' && Number.isInteger(item.question_version) &&
        Number.isInteger(item.slot_no) && ['MCQ', 'SUBJECTIVE'].includes(String(item.format)) &&
        typeof item.answered === 'boolean' && typeof item.availability === 'string' && strings(item.reasons) &&
        (item.question === null || typeof item.question === 'string'))
      if (item.choices !== undefined) required(Array.isArray(item.choices) && item.choices.every(
        choice => object(choice) && typeof choice.choice_id === 'string' && typeof choice.text === 'string'))
    }
  }
  return value as QuizSession
}
export function parseToday(value: unknown): Today {
  required(object(value) && typeof value.session_date === 'string' &&
    ['START', 'RESUME', 'NONE'].includes(String(value.generation_action)) &&
    (value.reason === null || typeof value.reason === 'string') && object(value.learning_state) &&
    typeof value.learning_state.pending === 'boolean' && typeof value.learning_state.recovery_required === 'boolean')
  if (value.session !== null) parseSession(value.session)
  required(value.job === null || (object(value.job) && typeof value.job.id === 'string' && typeof value.job.status === 'string'))
  return value as Today
}
export function parseReceipt(value: unknown): Receipt {
  required(object(value) && typeof value.response_id === 'string' && typeof value.grading_status === 'string' && typeof value.learning_status === 'string')
  return value as Receipt
}
export function parseItemResult(value: unknown): ItemResult {
  parseReceipt(value)
  required(object(value) && typeof value.item_id === 'string' && object(value.answer) &&
    (value.answer.format === 'MCQ' ? typeof value.answer.choice_id === 'string'
      : value.answer.format === 'SUBJECTIVE' && typeof value.answer.text === 'string') &&
    Number.isInteger(value.confidence) && typeof value.availability === 'string' && strings(value.reasons) &&
    nullableScore(value.score) && nullableScore(value.max_score))
  for (const key of ['feedback', 'explanation']) required(value[key] === undefined || typeof value[key] === 'string')
  for (const key of ['answer_choice_number', 'correct_choice_number']) {
    if (value[key] !== undefined) required([1, 2, 3, 4].includes(value[key] as number))
  }
  if (value.rubric !== undefined) {
    required(object(value.rubric) && typeof value.rubric.example_answer === 'string' && Array.isArray(value.rubric.criteria))
    for (const point of value.rubric.criteria) required(object(point) && typeof point.criterion_id === 'string' && typeof point.description === 'string' && Number.isInteger(point.points))
  }
  if (value.assessments !== undefined) required(Array.isArray(value.assessments) && value.assessments.every(
    a => object(a) && typeof a.criterion_id === 'string' && Number.isInteger(a.awarded_points) && typeof a.feedback === 'string'))
  if (value.claims !== undefined) required(Array.isArray(value.claims) && value.claims.every(
    c => object(c) && typeof c.claim_id === 'string' && typeof c.statement === 'string' &&
      object(c.qualifiers) && typeof c.qualifiers.technology === 'string' &&
      typeof c.qualifiers.version_scope === 'string' && typeof c.qualifiers.context === 'string'))
  required(value.error_claims === undefined || strings(value.error_claims))
  return value as ItemResult
}
export function parseSessionResult(value: unknown): SessionResult {
  parseSession(value)
  required(object(value) && nullableScore(value.total_score) && nullableScore(value.total_max_score) &&
    Number.isInteger(value.graded_count) && Number.isInteger(value.unanswered_count) &&
    typeof value.learning_pending === 'boolean' && typeof value.recovery_required === 'boolean')
  return value as SessionResult
}

export function parseHistory(value: unknown): QuizHistory {
  required(object(value) && Array.isArray(value.items) && value.items.length <= 100 &&
    (value.next_cursor === null || typeof value.next_cursor === 'string'))
  value.items.forEach(parseSession)
  return value as QuizHistory
}
export function parseLearningSummary(value: unknown): LearningSummary {
  required(object(value) && typeof value.as_of === 'string' && Number.isFinite(Date.parse(value.as_of)))
  for (const key of ['source_version', 'published_source_version']) {
    required(typeof value[key] === 'string' && /^\d+$/.test(value[key]))
  }
  for (const key of ['pending', 'recovery_required', 'projection_available']) required(typeof value[key] === 'boolean')
  required(Number.isInteger(value.preview_limit) && Number(value.preview_limit) > 0 && Number(value.preview_limit) <= 100)
  if (value.counts !== null) {
    required(object(value.counts))
    for (const key of ['studied', 'new', 'due', 'misconception', 'blocked_studied']) {
      required(Number.isInteger(value.counts[key]) && Number(value.counts[key]) >= 0)
    }
  }
  required(value.projection_available === (value.counts !== null))
  for (const key of ['new_units', 'due_units', 'weakest_units', 'misconception_units']) {
    const units = value[key]
    required(Array.isArray(units) && units.length <= Number(value.preview_limit))
    for (const unit of units) {
      required(object(unit) && strings(unit.reasons))
      for (const field of ['vault_id', 'concept_id', 'objective', 'title', 'effective_answer_count']) required(typeof unit[field] === 'string')
      required(/^\d+$/.test(String(unit.effective_answer_count)))
      required(unit.theta === null || (typeof unit.theta === 'number' && Number.isFinite(unit.theta) && unit.theta >= -3 && unit.theta <= 3))
      required(unit.uncertainty === null || (typeof unit.uncertainty === 'number' && Number.isFinite(unit.uncertainty) && unit.uncertainty >= 0 && unit.uncertainty <= 1))
      required(unit.next_review_at === null || (typeof unit.next_review_at === 'string' && Number.isFinite(Date.parse(unit.next_review_at))))
      required(Number.isInteger(unit.high_confidence_error_count) && Number(unit.high_confidence_error_count) >= 0)
    }
  }
  return value as LearningSummary
}

export function createTodayEntry() {
  let subscribers = 0
  let request: Promise<Today> | undefined
  let cancelled = false
  return {
    open(csrf: string) {
      subscribers += 1
      // 한 번의 실제 화면 진입을 공유합니다. StrictMode 재실행·인증 재확인은 재생성하지 않습니다.
      if (!request) {
        const enteredVisible = document.visibilityState === 'visible'
        request = (async () => {
          const value = parseToday(await apiRequest('/api/v1/quiz/today'))
          if (enteredVisible && !cancelled && subscribers > 0 && document.visibilityState === 'visible' &&
              value.generation_action !== 'NONE') {
            return parseToday(await postQuiz('/today/generate', csrf, {}))
          }
          return value
        })()
      }
      return request
    },
    close() {
      subscribers = Math.max(0, subscribers - 1)
      // StrictMode의 같은 작업 안 재연결만 허용하고 실제 이탈/인증 중단은 유지합니다.
      queueMicrotask(() => { if (subscribers === 0) cancelled = true })
    },
  }
}
