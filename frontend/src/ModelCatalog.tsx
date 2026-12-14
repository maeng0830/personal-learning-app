import { useEffect, useRef, useState } from 'react'
import { apiRequest, object, QuizRequestError, required } from './quiz-api'

const path = '/api/v1/llm/models'
const states = {
  SELECTABLE: '선택 가능', CHECK_ACCESS: '목록에 없음 · 접근 권한 확인',
  UNVERIFIED: '앱 호환성 확인 필요', UNPRICED: '단가 미등록', RETIRED: '지원 종료',
}
const messages: Record<string, string> = {
  ACCESS_DENIED: 'OpenAI 키와 프로젝트 사용자 역할에 모델 목록 읽기 권한이 있는지 확인하세요.',
  INVALID_RESPONSE: '응답 형식을 확인할 수 없습니다.',
  DISABLED: '서버의 외부 전송 설정을 확인하세요.',
  CONNECTION_FAILED: 'OpenAI에 연결하지 못했습니다.',
  PROVIDER_ERROR: 'OpenAI에서 요청을 처리하지 못했습니다.',
}
function catalog(value: unknown) {
  required(object(value) && typeof value.sync_enabled === 'boolean' && Array.isArray(value.models)
    && (value.last_error === null || typeof value.last_error === 'string')
    && (value.synced_at === null || typeof value.synced_at === 'string'))
  const models = value.models.map((row: unknown) => {
    required(object(row) && typeof row.id === 'string' && typeof row.status === 'string'
      && Object.hasOwn(states, row.status) && (row.shutdown_date === null || typeof row.shutdown_date === 'string'))
    return { id: row.id, status: row.status as keyof typeof states, shutdown: row.shutdown_date }
  })
  return { models, synced: value.synced_at, error: value.last_error, allowed: value.sync_enabled }
}

type Props = {
  csrf: string; enabled: boolean; onExpired: () => void; update: (models: string[]) => void
}

export default function ModelCatalog({ csrf, enabled, onExpired, update }: Props) {
  const [data, setData] = useState<ReturnType<typeof catalog> | null>(null)
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  const [attempt, setAttempt] = useState(0)
  const active = useRef<AbortController | null>(null)
  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    active.current = controller
    apiRequest(path, { signal: controller.signal }).then(catalog).then(next => {
      if (!controller.signal.aborted) {
        setData(next)
        setProblem('')
        update(next.models.filter(m => m.status === 'SELECTABLE').map(m => m.id))
      }
    }).catch(error => {
      if (controller.signal.aborted) return
      if (error instanceof QuizRequestError && error.status === 401) onExpired()
      setProblem('저장된 목록을 읽지 못했습니다.')
    })
    return () => active.current?.abort()
  }, [enabled, attempt, onExpired, update])
  async function sync() {
    if (!enabled || busy || !data?.allowed) return
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    setBusy(true)
    setProblem('')
    try {
      const next = catalog(await apiRequest(path + '/sync', {
        method: 'POST', signal: controller.signal, headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, body: '{}',
      }))
      if (controller.signal.aborted) return
      setData(next)
      update(next.models.filter(m => m.status === 'SELECTABLE').map(m => m.id))
    } catch (error) {
      if (controller.signal.aborted) return
      if (error instanceof QuizRequestError && error.status === 401) onExpired()
      setProblem(error instanceof QuizRequestError && error.code === 'SYNC_BUSY'
        ? '다른 화면에서 갱신 중입니다.' : '갱신 결과를 확인하지 못했습니다.')
    } finally { setBusy(false) }
  }
  return <section aria-label="OpenAI 모델 목록">
    <h2>OpenAI 모델 목록</h2>
    <p>목록 업데이트를 누르면 서버가 OpenAI에 모델 이름을 요청합니다. 학습 자료와 답변은 보내지 않습니다.</p>
    {problem && <p role="alert">{problem} <button className="secondary" disabled={busy || !enabled}
      onClick={() => setAttempt(n => n + 1)}>저장된 목록 다시 읽기</button></p>}
    {data && <>
      <p>{data.synced ? '마지막 확인 · ' + new Date(data.synced).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' }) + ' (서울)'
        : '아직 계정에서 확인한 목록이 없습니다. 앱에서 검증한 모델을 표시합니다.'}</p>
      {!data.allowed && <p className="help">업데이트하려면 서버에 키를 등록하고 외부 전송을 허용해야 합니다.</p>}
      <button className="secondary" disabled={!enabled || !data.allowed || busy} onClick={() => void sync()}>
        {busy ? '확인 중…' : '모델 목록 업데이트'}
      </button>
      {data.error && <p role="status">목록 갱신 실패 · {messages[data.error] ?? '잠시 후 다시 시도하세요.'} 기존 목록과 설정을 유지합니다.</p>}
      <details><summary>모델별 선택 조건 보기</summary>
        <p>앱에서 출제·채점 방식과 단가를 확인한 모델만 선택할 수 있습니다. 실제 호출 권한은 다를 수 있습니다.</p>
        <ul className="learning-units">{data.models.map(m => <li key={m.id}>
          <strong>{m.id}</strong> · {states[m.status]}{m.shutdown && ' · 종료일 ' + m.shutdown}
        </li>)}</ul>
      </details>
    </>}
  </section>
}
