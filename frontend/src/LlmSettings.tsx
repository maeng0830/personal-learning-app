import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { useApiQuery } from './useApiQuery'
import ModelCatalog from './ModelCatalog'
import { apiRequest, object, QuizRequestError, required } from './quiz-api'

const path = '/api/v1/llm/policies'
const purposes = ['QUIZ_GENERATION', 'SUBJECTIVE_GRADING'] as const
type Purpose = typeof purposes[number]
const labels = { QUIZ_GENERATION: '퀴즈 출제', SUBJECTIVE_GRADING: '주관식 채점' }
const statuses = {
  UNSET: '미설정',
  UNSUPPORTED: '현재 지원하지 않는 설정입니다. 새 설정을 선택해 주세요.',
  PRICE_UNAVAILABLE: '기존 모델의 단가를 확인할 수 없습니다. 다른 모델을 선택해 주세요.',
  KEY_UNAVAILABLE: '서버 키를 확인할 수 없어 사용할 수 없습니다.',
  CONFIGURED: '설정 완료',
}
type Policy = {
  version: number; status: keyof typeof statuses
  model?: string; max_output_tokens?: number; timeout_seconds?: number
}
type Settings = { key_available: boolean; models: string[]; policies: Record<Purpose, Policy> }
type Props = { enabled: boolean; csrf: string; onExpired: () => void }

function parseBudget(value: unknown) {
  required(object(value) && typeof value.month === 'string' && /^\d{4}-\d{2}$/.test(value.month)
    && typeof value.execution_approved === 'boolean' && typeof value.reconciliation_required === 'boolean')
  function amount(raw: unknown) {
    required(typeof raw === 'string' && /^\d+(\.\d+)?$/.test(raw))
    return raw.includes('.') ? raw.replace(/0+$/, '').replace(/\.$/, '') : raw
  }
  return {
    month: value.month, limit: amount(value.limit_usd), remaining: amount(value.remaining_usd),
    settled: amount(value.settled_usd), reserved: amount(value.reserved_usd),
    approved: value.execution_approved, held: value.reconciliation_required,
  }
}

function Budget({ enabled, onExpired }: Props) {
  const { data, error, refresh } = useApiQuery('/api/v1/llm/budget', parseBudget, enabled, onExpired)
  return <section aria-labelledby="budget-title">
    <h2 id="budget-title">이번 달 공용 예산</h2>
    {error ? <div role="status">예산을 확인할 수 없습니다. <button className="secondary" onClick={refresh}>새로고침</button></div>
      : !data ? <p role="status">예산 확인 중</p> : <>
        <p className="help">{data.month} · 서울 기준 · 출제와 채점 합산 (USD)</p>
        <dl className="budget-values">
          <div><dt>월 한도</dt><dd>{data.limit}</dd></div>
          <div><dt>확정·조정</dt><dd>{data.settled}</dd></div>
          <div><dt>미확정 예약</dt><dd>{data.reserved}</dd></div>
          <div><dt>남은 예산</dt><dd>{data.remaining}</dd></div>
        </dl>
        {data.held && <p className="error-notice">비용 대조가 필요합니다. 복구 절차를 마칠 때까지 새 호출을 보류합니다.</p>}
        {data.remaining === '0' && <p>남은 예산이 없어 새 호출을 할 수 없습니다.</p>}
        <p>{data.approved
          ? '서버에서 외부 전송을 허용했습니다. 두 목적의 설정과 예산을 확인한 후 호출합니다.'
          : '서버에서 외부 전송을 차단하고 있습니다. 모델 설정은 저장할 수 있습니다.'}</p>
        <p className="help">토큰 계산과 모델 호출에 같은 검증 자료가 두 번 전송됩니다. 채점에는 제출한 답변도 포함됩니다.</p>
        <p className="help">입력 토큰 계산에 별도 요금이 발생하면 위 예산에 포함되지 않습니다. 실제 청구액은 OpenAI에서 확인하세요.</p>
      </>}
  </section>
}

function parsePolicy(value: unknown, purpose: Purpose): Policy {
  required(object(value) && typeof value.status === 'string' && Object.hasOwn(statuses, value.status))
  required(Number.isSafeInteger(value.version) && (value.status === 'UNSET' ? value.version === 0 : Number(value.version) > 0))
  if (value.status !== 'UNSET' && value.status !== 'UNSUPPORTED') {
    required(value.purpose === purpose && value.provider === 'OPENAI' && typeof value.model === 'string'
      && Number.isInteger(value.max_output_tokens) && Number.isInteger(value.timeout_seconds))
  }
  return value as Policy
}
async function getSettings(signal: AbortSignal): Promise<Settings> {
  const data = await apiRequest(path, { signal })
  required(object(data) && typeof data.key_available === 'boolean' && object(data.policies)
    && Array.isArray(data.models) && data.models.every(model => typeof model === 'string'))
  for (const purpose of purposes) parsePolicy(data.policies[purpose], purpose)
  return data as Settings
}

function draftFrom(policy: Policy) {
  return {
    version: policy.version, model: policy.model ?? '',
    tokens: String(policy.max_output_tokens ?? ''), timeout: String(policy.timeout_seconds ?? ''),
  }
}

function mergeSettings(current: Settings, purpose: Purpose, result: Settings | Policy): Settings {
  const latest = 'policies' in result ? result : current
  const policies = 'policies' in result ? { ...result.policies } : { ...current.policies, [purpose]: result }
  // 조회 중 다른 목적의 저장이 완료되면 더 높은 버전을 유지합니다.
  for (const key of purposes) {
    if (current.policies[key].version > policies[key].version) policies[key] = current.policies[key]
  }
  return { ...latest, policies }
}

function PolicyForm({ purpose, settings, enabled, csrf, onExpired, update }: Props & {
  purpose: Purpose; settings: Settings; update: (result: Settings | Policy) => void
}) {
  const policy = settings.policies[purpose]
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  // 다른 목적에서 다시 조회해도 편집을 시작한 버전과 입력은 함께 유지합니다.
  const [draft, setDraft] = useState(() => draftFrom(policy))
  const stale = draft.version !== policy.version
  const model = settings.models.includes(draft.model) ? draft.model : ''
  const disabled = !enabled || pending || !settings.key_available || !settings.models.length
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => active.current?.abort(), [])
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (disabled || stale || !model) return
    await request(async signal => {
      const value = await apiRequest(path + '/' + purpose, {
        method: 'PUT', signal, headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
        body: JSON.stringify({
          expected_version: draft.version, provider: 'OPENAI', model,
          max_output_tokens: Number(draft.tokens), timeout_seconds: Number(draft.timeout),
        }),
      })
      const saved = parsePolicy(value, purpose)
      required(saved.version === draft.version + 1 && saved.status === 'CONFIGURED')
      if (!signal.aborted) {
        update(saved)
        setDraft(draftFrom(saved))
        setNotice('저장했습니다.')
      }
    })
  }
  async function request(action: (signal: AbortSignal) => Promise<void>) {
    if (!enabled || active.current) return
    const controller = new AbortController()
    active.current = controller
    setPending(true)
    setNotice('')
    setError('')
    try {
      await action(controller.signal)
    } catch (reason) {
      if (controller.signal.aborted) return
      if (reason instanceof QuizRequestError && reason.status === 401) onExpired()
      setError(reason instanceof Error ? reason.message : '설정을 다시 확인해 주세요.')
    } finally { active.current = null; setPending(false) }
  }
  function reload() {
    void request(async signal => {
      const latest = await getSettings(signal)
      if (!signal.aborted) {
        update(latest)
        setDraft(draftFrom(latest.policies[purpose]))
        setNotice('최신 설정을 불러왔습니다.')
      }
    })
  }
  return <section aria-labelledby={purpose} aria-busy={pending}>
    <div className="status-heading">
      <span className={'dot ' + (policy.status === 'CONFIGURED' ? 'ready' : '')} />
      <h2 id={purpose}>{labels[purpose]}</h2>
    </div>
    <p>{statuses[policy.status]}{policy.version > 0 && ' · 버전 ' + policy.version}
      {policy.model && ' · ' + policy.model}</p>
    <form onSubmit={submit} onChange={() => setNotice('')}>
      <fieldset className="policy-fields" disabled={disabled}>
        <label>OpenAI 모델
          <select name="model" required value={model} onChange={e => setDraft({ ...draft, model: e.target.value })}>
            <option value="" disabled>모델 선택</option>
            {settings.models.map(model => <option key={model} value={model}>{model}</option>)}
          </select>
        </label>
        <label>최대 출력 토큰
          <input name="tokens" type="number" required min="16" max="128000" value={draft.tokens}
            onChange={e => setDraft({ ...draft, tokens: e.target.value })} />
          <small>16~128,000 토큰</small>
        </label>
        <label>제한 시간(초)
          <input name="timeout" type="number" required min="1" max="2147483647" value={draft.timeout}
            onChange={e => setDraft({ ...draft, timeout: e.target.value })} />
          <small>1초 이상</small>
        </label>
      </fieldset>
      {draft.model && !model && <p className="error" role="alert">선택한 모델을 사용할 수 없습니다. 모델을 다시 선택해 주세요.</p>}
      <button disabled={disabled || stale || !model}>{labels[purpose]} 설정 저장</button>
    </form>
    {(error || stale) && <div className="error-notice" role="alert">
      <p>{error || '편집 중에 설정이 변경되었습니다. 최신 설정을 불러와 주세요.'}</p>
      <button className="secondary" type="button" onClick={reload} disabled={pending || !enabled}>이 입력을 버리고 최신 설정 불러오기</button>
    </div>}
    <p role="status">{!stale && notice}</p>
  </section>
}

export default function LlmSettings(props: Props) {
  const { enabled, onExpired } = props
  const [data, setData] = useState<Settings | null>(null)
  const updateModels = useCallback((models: string[]) => setData(previous => previous && { ...previous, models }), [])
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!enabled || data) return
    const controller = new AbortController()
    getSettings(controller.signal).then(value => {
      if (!controller.signal.aborted) setData(value)
    }).catch(reason => {
      if (controller.signal.aborted) return
      if (reason instanceof QuizRequestError && reason.status === 401) onExpired()
      setFailed(true)
    })
    return () => controller.abort()
  }, [enabled, onExpired, attempt, data])
  return <>
    <h1 tabIndex={-1} id="learning-title">LLM 설정</h1>
    <p className="intro">출제와 채점에 사용할 모델을 각각 설정합니다. 저장해도 기존 작업은 바뀌지 않으며 비용이 발생하지 않습니다.</p>
    <Budget {...props} />
    {!data && (failed ? <div className="error-notice" role="alert">
      <p>설정을 불러오지 못했습니다.</p>
      <button type="button" className="secondary" onClick={() => { setFailed(false); setAttempt(n => n + 1) }}>다시 시도</button>
    </div> : <p role="status">설정을 확인하고 있습니다.</p>)}
    {data && <>
      <ModelCatalog {...props} update={updateModels} />
      {!data.key_available && <p className="error-notice" role="alert">서버에 유효한 형식의 OpenAI 키가 없어 저장할 수 없습니다. 서버 환경변수 OPENAI_API_KEY를 설정하고 앱을 다시 기동해 주세요.</p>}
      {!data.models.length && <p className="error-notice" role="alert">지금 선택 가능한 모델이 없습니다. 모델별 선택 조건을 확인하세요.</p>}
      {purposes.map(purpose => <PolicyForm key={purpose} {...props} purpose={purpose} settings={data}
        update={result => setData(previous => previous && mergeSettings(previous, purpose, result))} />)}
    </>}
  </>
}
