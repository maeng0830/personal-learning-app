import { useState } from 'react'
import { QuizRequestError } from './quiz-api'
import { approveStudy, knowledge, parseStudy } from './review-api'
import type { Issue, Study } from './review-api'
import { useApiQuery } from './useApiQuery'

type Props = { issue: Issue; enabled: boolean; csrf: string; onExpired: () => void }

function ClaimContent({ title, value }: { title: string; value: Study['current'] }) {
  return <div className="review-row">
    <strong>{title} · {value.concept_id}</strong>
    <p className="preserve-lines">{value.statement}</p>
    <p className="preserve-lines">{value.technology} · {value.version_scope} · {value.context}</p>
    <details><summary>내용 해시</summary><code>{value.content_hash}</code></details>
  </div>
}

function Approval({ study, path, enabled, csrf, onExpired, refresh }: Props & {
  study: Study; path: string; refresh: () => void
}) {
  const [confirmed, setConfirmed] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  async function approve() {
    if (!enabled || pending || !confirmed) return
    setPending(true)
    setError('')
    try {
      await approveStudy(path, csrf, study)
    } catch (err) {
      if (err instanceof QuizRequestError && err.status === 401) onExpired()
      setError(err instanceof QuizRequestError ? err.message : '승인 결과를 확인하지 못했습니다. 최신 상태를 확인해 주세요.')
      setPending(false)
      setConfirmed(false)
    } finally {
      refresh()
    }
  }
  return <>
    {error && <p role="alert" className="error">{error}</p>}
    <fieldset disabled={!enabled || pending}>
      <label className="choice">
        <input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
        수정 이유와 현재 내용의 적용 조건·근거를 확인했습니다.
      </label>
      <button disabled={!confirmed} onClick={() => void approve()}>{pending ? '승인 상태 확인 중' : '학습 범위에 추가'}</button>
    </fieldset>
  </>
}

function StudyDetail(props: Props & { claim: string }) {
  const { issue, claim, enabled, onExpired } = props
  const path = '/issues/' + issue.id + '/study/' + encodeURIComponent(claim)
  const { data, error, refresh } = useApiQuery(knowledge + path, parseStudy, enabled, onExpired)
  if (error) return <p role="alert" className="error">{error.message}</p>
  if (!data) return <p role="status">현재 지식을 확인하고 있습니다.</p>
  if (data.issue_version !== issue.version || data.claim_id !== claim) {
    return <p role="alert">검토 상태가 변경됐습니다. 최신 수정안을 확인해 주세요.</p>
  }
  const changed = data.confirmed.content_hash !== data.current.content_hash
  return <>
    {changed && <>
      <p role="status">정정 완료 후 내용이 바뀌었습니다. 학습 승인은 현재 내용에만 적용됩니다.</p>
      <ClaimContent title="정정 완료 당시" value={data.confirmed} />
    </>}
    <ClaimContent title="현재 내용" value={data.current} />
    {data.evidence.map((entry, i) => <div className="review-row" key={i}>
      <strong>현재 근거 {i + 1} · {entry.kind}</strong>
      <p className="preserve-lines">{entry.reference}</p>
      <p className="preserve-lines">{entry.excerpt}</p>
    </div>)}
    {data.other_blocks && <p>다른 이슈가 남아 있어 이 승인만으로는 출제할 수 없습니다.</p>}
    {data.approved && <p className="status-label" role="status">현재 내용의 학습 편입을 승인했습니다.</p>}
    {data.reasons.length > 0 ? <p role="status">{data.reasons.includes('BLOCKING_ISSUE')
      ? '차단 이슈가 다시 확인됐습니다. 새 정정 결과를 확인해 주세요.'
      : '현재 동기화·학습 범위·검증 조건을 충족하지 않아 출제할 수 없습니다.'}</p>
      : !data.approved && <Approval key={data.import_id} {...props} path={path} study={data} refresh={refresh} />}
  </>
}

export default function CorrectionStudy(props: Props) {
  const [claim, setClaim] = useState('')
  return <section>
    <h2>정정 내용 학습</h2>
    <p>하나씩 선택해 내용을 확인하고 승인하세요. 승인하지 않은 내용은 계속 제외됩니다. 승인해도 점수나 숙련도는 바뀌지 않습니다.</p>
    <label htmlFor="study-claim">학습할 내용</label>
    <select id="study-claim" value={claim} onChange={event => setClaim(event.target.value)}>
      <option value="">내용 선택</option>
      {props.issue.claims.map((id, i) => <option key={id} value={id}>내용 {i + 1} · {id}</option>)}
    </select>
    {claim && <StudyDetail key={claim} {...props} claim={claim} />}
  </section>
}
