import { useState } from 'react'
import { amount, readBudget } from './budget'
import { object, required } from './quiz-api'
import { useApiQuery } from './useApiQuery'

const sources = { CHECKED: '수동 대조', SETTLED: '정산 완료', PENDING: '비용 확인 중' }

function tokens(value: unknown) {
  required(value === null || (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0))
  return value === null ? '미확인' : value.toLocaleString('ko-KR')
}

function entry(row: Record<string, unknown>) {
  required(typeof row.model === 'string' && (row.purpose === 'QUIZ_GENERATION' || row.purpose === 'SUBJECTIVE_GRADING'))
  return {
    purpose: row.purpose === 'QUIZ_GENERATION' ? '출제' : '주관식 채점', model: row.model,
    input: tokens(row.input_tokens), output: tokens(row.output_tokens), cost: amount(row.amount_usd),
  }
}

function parseUsage(value: unknown) {
  required(object(value) && Array.isArray(value.attempts) && Array.isArray(value.groups)
    && typeof value.count === 'number' && typeof value.page_size === 'number' && value.page_size > 0
    && typeof value.current_month === 'string')
  const attempts = value.attempts.map((row: unknown) => {
    required(object(row) && typeof row.attempt_id === 'string' && typeof row.reserved_at === 'string'
      && typeof row.review_required === 'boolean' && typeof row.source === 'string' && Object.hasOwn(sources, row.source)
      && (row.http_status === null || typeof row.http_status === 'number')
      && (row.error_code === null || typeof row.error_code === 'string'))
    return {
      ...entry(row), id: row.attempt_id, time: new Date(row.reserved_at).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' }),
      review: row.review_required, source: sources[row.source as keyof typeof sources], status: row.http_status, error: row.error_code,
      counted: tokens(row.counted_input), cached: tokens(row.cached_tokens), written: tokens(row.cache_write_tokens),
      reasoning: tokens(row.reasoning_tokens), reserved: amount(row.reserved_usd),
      settled: row.settled_usd === null ? '미확인' : amount(row.settled_usd),
    }
  })
  const groups = value.groups.map((row: unknown) => {
    required(object(row) && typeof row.day === 'string' && typeof row.count === 'number')
    return { ...entry(row), day: row.day, count: row.count, pending: amount(row.pending_usd) }
  })
  return { budget: readBudget(value.budget), current: value.current_month, adjustment: amount(value.adjustment_usd),
    attempts, groups, total: value.count, pages: Math.ceil(value.count / value.page_size) }
}

type Props = { enabled: boolean; onExpired: () => void }
export default function LlmUsage(props: Props) {
  const [query, change] = useState({ month: '', page: 1 })
  return <>
    <h1 id="learning-title" tabIndex={-1}>사용량 및 비용</h1>
    <p className="intro">서울 시간 기준으로 출제와 채점에 쓴 예산을 확인합니다. 금액 단위는 미국 달러(USD)입니다.</p>
    <Report key={query.month + ':' + query.page} {...props} {...query} change={change} />
  </>
}

function Report({ enabled, onExpired, month, page, change }: Props & {
  month: string; page: number; change: (query: { month: string; page: number }) => void
}) {
  const path = '/api/v1/llm/usage?page=' + page + (month ? '&month=' + month : '')
  const { data, error, refresh } = useApiQuery(path, parseUsage, enabled, onExpired, undefined, false)
  if (error) return <p role="alert">사용량을 불러오지 못했습니다. <button onClick={refresh}>다시 시도</button></p>
  if (!data) return <p role="status">사용량을 확인하고 있습니다.</p>
  const { budget, attempts, total, groups, pages } = data
  function step(delta: number) {
    const date = new Date(budget.month + '-01T00:00:00Z')
    date.setUTCMonth(date.getUTCMonth() + delta)
    change({ month: date.toISOString().slice(0, 7), page: 1 })
  }
  return <>
    <section aria-labelledby="usage-month">
      <div className="usage-line">
        <h2 id="usage-month">{budget.month} 예산</h2>
        <button className="secondary" disabled={budget.month === '1000-01'} onClick={() => step(-1)}>이전 달</button>
        <button className="secondary" disabled={budget.month >= data.current} onClick={() => step(1)}>다음 달</button>
        <button className="secondary" onClick={() => change({ month: '', page: 1 })} disabled={!month && page === 1}>이번 달</button>
      </div>
      <dl className="budget-values">
        <div><dt>월 한도</dt><dd>{budget.limit}</dd></div>
        <div><dt>확정·조정</dt><dd>{budget.settled}</dd></div>
        <div><dt>비용 확인 중</dt><dd>{budget.reserved}</dd></div>
        <div><dt>남은 예산</dt><dd>{budget.remaining}</dd></div>
      </dl>
      {budget.held && <p className="error-notice">현재 비용 대조가 필요해 새 호출이 보류됩니다.</p>}
      <p className="help">확인 중인 비용은 예약한 금액만큼 남은 예산에서 잠시 뺍니다. 복원 후 월 조정액 {data.adjustment}은 확정·조정에만 포함됩니다.</p>
      <p className="help">입력 토큰 계산의 별도 요금이나 크레딧 적용 후 실제 결제액은 OpenAI에서 확인하세요.</p>
    </section>
    <section aria-labelledby="usage-calls">
      <div className="usage-line"><h2 id="usage-calls">호출 시도 {total}건</h2>
        <button className="secondary" onClick={refresh}>새로고침</button></div>
      {!total ? <p>이 달에 비용을 예약한 호출이 없습니다.</p> : <>
        <p className="help">한 번에 여러 문제를 출제해도 한 건으로 셉니다. 재시도는 따로 표시합니다.</p>
        <details className="usage-group">
          <summary>일자·목적·모델별 합계</summary>
          <p className="help">금액에는 확인 중인 예약도 포함합니다. 토큰은 사용량이 확인된 응답만 더합니다.</p>
          {groups.map(g => <p key={g.day + g.model + g.purpose}>{g.day} · {g.purpose} · {g.model} · {g.count}건<br />
            입력 {g.input} · 출력 {g.output} · {g.cost} USD (확인 중 {g.pending})</p>)}
        </details>
        {attempts.map(a => <details className="usage-entry" key={a.id}>
          <summary><span>{a.purpose} · {a.model}</span>
            <strong>{a.review && '추가 대조 필요 · '}{a.source} · {a.cost} USD</strong>
            <small>{a.time} · 입력 {a.input} · 출력 {a.output} 토큰</small>
          </summary>
          {a.review && <p>기록이 일치하지 않아 추가 대조가 필요합니다. 위 금액은 현재 예산에 반영한 값입니다.</p>}
          <p>최초 예약 {a.reserved} · 응답 기준 정산 {a.settled} USD</p>
          <p>사전 계산 입력 {a.counted} · 캐시 읽기 {a.cached} · 캐시 쓰기 {a.written} · 추론 {a.reasoning}</p>
          <p className="help">사전 계산은 실제 사용량과 다를 수 있습니다. 캐시와 추론 토큰은 입력과 출력에 이미 포함됩니다.</p>
          <p className="help">HTTP {a.status ?? '미확인'}{a.error && ' · ' + a.error} · 시도 ID {a.id}</p>
        </details>)}
        {pages > 1 && <div className="actions">
          <button disabled={page <= 1} onClick={() => change({ month: budget.month, page: page - 1 })}>이전 페이지</button>
          <span>{page} / {pages}</span>
          <button disabled={page >= pages} onClick={() => change({ month: budget.month, page: page + 1 })}>다음 페이지</button>
        </div>}
      </>}
    </section>
  </>
}
