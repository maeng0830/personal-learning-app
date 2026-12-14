import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import CorrectionStudy from './CorrectionStudy'
import { QuizRequestError } from './quiz-api'
import {
  actions, decide, importReview, issueLabels, knowledge, parseInbox, parseIssue, requestLabels,
} from './review-api'
import type { Action, Issue } from './review-api'
import { useApiQuery } from './useApiQuery'

const path = '/knowledge/issues'
type Props = {
  enabled: boolean; csrf: string; onExpired: () => void; navigate: (url: string) => void
}

function status(issue: Pick<Issue, 'status' | 'request_status'>) {
  return issueLabels[issue.status] + (issue.request_status ? ' · ' + requestLabels[issue.request_status] : '')
}

function failure(error: unknown, onExpired: Props['onExpired']) {
  if (error instanceof QuizRequestError) {
    if (error.status === 401) onExpired()
    if (error.code === 'MANIFEST_NOT_FOUND') return '등록된 검토 폴더에서 해당 파일을 찾지 못했습니다.'
    if (error.status === 422 && error.code !== 'INVALID_INPUT') return '검토 파일의 형식과 해시를 확인해 주세요.'
    return error.message
  }
  return '저장 결과를 확인하지 못했습니다. 다시 요청하기 전에 목록과 결정 이력을 확인해 주세요.'
}

function Inbox({ enabled, csrf, onExpired, navigate }: Props) {
  const query = useApiQuery(knowledge + '/issues', parseInbox, enabled, onExpired)
  const [filter, setFilter] = useState('')
  const [manifest, setManifest] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const active = useRef(false)
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  const visible = query.data?.filter(row => !filter || row.status === filter)
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!enabled || busy) return
    if (!/^[a-z][a-z0-9_]{0,31}-[a-z0-9][a-z0-9_-]{0,94}$/.test(manifest)) {
      setError('경로와 확장자를 제외한 검토 파일 ID를 입력해 주세요.')
      return
    }
    setBusy(true)
    setError('')
    try {
      const id = await importReview(csrf, manifest)
      if (active.current) navigate(path + '/' + id)
    } catch (err) {
      setError(failure(err, onExpired))
    } finally {
      setBusy(false)
    }
  }
  return <>
    <h1 id="learning-title" tabIndex={-1}>검토함</h1>
    <p className="intro">수정안을 검토하고 승인한 요청이 어디까지 진행됐는지 확인합니다.</p>
    <section>
      <h2>검토 파일 가져오기</h2>
      <p className="help">먼저 <a href="/knowledge/sync">자료 동기화</a>에서 최신 지식을 가져오세요. 등록된 검토 폴더에서 파일을 읽습니다.</p>
      <form onSubmit={submit}>
        <label htmlFor="manifest">검토 파일 ID</label>
        <div className="review-import">
          <input id="manifest" placeholder="knowledge-review-17" value={manifest} required
            autoComplete="off" disabled={busy} onChange={event => setManifest(event.target.value)} />
          <button disabled={!enabled || busy}>{busy ? '가져오는 중' : '가져오기'}</button>
        </div>
        {error && <p role="alert" className="error">{error}</p>}
      </form>
    </section>
    <section>
      <label htmlFor="issue-filter">검토 상태</label>
      <select id="issue-filter" value={filter} onChange={event => setFilter(event.target.value)}>
        <option value="">전체</option>
        {Object.entries(issueLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>
      {query.error && <p role="alert" className="error">{query.error.message} 목록이 최신인지 확인할 수 없습니다.</p>}
      {!visible && !query.error && <p role="status">목록을 불러오고 있습니다.</p>}
      {visible && <p role="status">{visible.length ? '검토 이슈 ' + visible.length + '건'
        : filter ? '해당 상태의 이슈가 없습니다.' : '등록된 이슈가 없습니다.'}</p>}
      {visible?.map(row => <article className="review-row" key={row.id}>
        <span className="status-label">{status(row)}</span>
        <h3><a href={path + '/' + row.id}>{row.preview.trim() || row.issue_id}</a></h3>
        <small>{row.scope_key} · {row.issue_id}{row.revision && ' · 수정안 ' + row.revision}</small>
      </article>)}
    </section>
  </>
}

function Proposal({ issue }: { issue: Issue }) {
  return <>
    <section>
      <h2>수정 이유와 근거</h2>
      <p className="preserve-lines">{issue.explanation}</p>
      <p className="preserve-lines">적용 조건 · {issue.version_scope}</p>
      <details><summary>관련 내용 {issue.claims.length}개 · ID 보기</summary>{issue.claims.join(', ')}</details>
      <p className="help">과거 버전을 포함해 이 내용을 참조한 문항은 {issue.related_item_count}개입니다.
        실제 무효화 여부는 지식 동기화 시 판정합니다.</p>
      {issue.sources.map((entry, i) => <div key={i} className="review-row">
        <strong>근거 {i + 1} · {entry.kind}</strong>
        <p className="preserve-lines">{entry.reference}</p>
        <p className="preserve-lines">{entry.excerpt}</p>
      </div>)}
    </section>
    <section>
      <h2>노트 한 곳 교체</h2>
      <p>대상 노트 · {issue.source_id}</p>
      <details><summary>노트 버전과 교체 위치</summary>
        <p>{issue.source_snapshot_id}</p>
        <p className="help">파일 시작을 0으로 센 UTF-8 바이트 위치 {issue.start_byte}</p></details>
      <div className="review-patch">
        <div><strong>원문</strong><p className="preserve-lines">{issue.before}</p></div>
        <div><strong>교체 문구</strong><p className="preserve-lines">{issue.after}</p></div>
      </div>
      <details><summary>승인 대상 해시 확인</summary>
        <p>노트 전체 <code>{issue.expected_note_hash}</code></p>
        <p>수정안 <code>{issue.patch_hash}</code></p>
      </details>
    </section>
  </>
}

function Decisions({ issue, enabled, csrf, onExpired, refresh }: Props & { issue: Issue; refresh: () => void }) {
  const [draft, setDraft] = useState({ version: issue.version, confirmed: false, reason: '' })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const stale = draft.version < issue.version
  const waiting = draft.version > issue.version
  const editable = issue.status === 'OPEN' || issue.status === 'DEFERRED'
  const locked = stale || waiting || busy || !enabled
  async function save(action: Action) {
    if (locked || !editable || (action === 'APPROVE' && !draft.confirmed)) return
    setBusy(true)
    setError('')
    try {
      await decide(csrf, issue, action, draft.reason)
      setDraft({ version: issue.version + 1, confirmed: false, reason: '' })
    } catch (err) {
      setError(failure(err, onExpired))
      setDraft({ ...draft, confirmed: false })
    } finally {
      refresh()
      setBusy(false)
    }
  }
  return <>
    {error && <p className="error-notice" role="alert">{error}</p>}
    {editable && <section>
      <h2>검토 결정</h2>
      <p>승인하면 요청이 저장됩니다. 실제 수정은 별도의 Vault 작업에서 진행합니다.</p>
      {waiting && <p role="status">저장된 결정을 확인하고 있습니다.</p>}
      {stale && <div role="alert">
        <p>검토 상태가 바뀌었습니다. 위에 표시된 최신 수정안을 다시 확인해 주세요.</p>
        <button className="secondary" disabled={busy} onClick={() => {
          setDraft({ version: issue.version, confirmed: false, reason: '' })
          setError('')
        }}>이전 입력을 지우고 다시 검토</button>
      </div>}
      <fieldset disabled={locked}>
        <label className="choice"><input type="checkbox" checked={!stale && draft.confirmed}
          onChange={event => setDraft({ ...draft, confirmed: event.target.checked })} />
          원문과 교체 범위를 확인했습니다.</label>
        <div className="actions">
          <button disabled={!draft.confirmed} onClick={() => void save('APPROVE')}>수정 승인</button>
          {issue.status === 'OPEN' && <button className="secondary" onClick={() => void save('DEFER')}>보류</button>}
        </div>
        <label htmlFor="reason">이의 제기 사유 (최대 800자)</label>
        <textarea id="reason" rows={3} maxLength={800} value={draft.reason}
          onChange={event => setDraft({ ...draft, reason: event.target.value })} />
        <button className="secondary" disabled={!draft.reason.trim()} onClick={() => void save('DISPUTE')}>이의 제기</button>
      </fieldset>
    </section>}
    <section>
      <h2>결정 이력</h2>
      {!issue.decisions.length && <p>아직 기록된 결정이 없습니다.</p>}
      {issue.decisions.map(row => <div className="review-row" key={row.version}>
        <strong>수정안 {row.revision} · {actions[row.action]}</strong>
        <p className="help">{new Date(row.decided_at).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })} (서울)</p>
        {row.reason && <p className="preserve-lines">{row.reason}</p>}
        {row.request_status && <p>{requestLabels[row.request_status]} · 요청 ID {row.request_id}</p>}
      </div>)}
    </section>
  </>
}

function Detail(props: Props & { issueId: string }) {
  const { data, error, refresh } = useApiQuery(knowledge + '/issues/' + props.issueId, parseIssue, props.enabled, props.onExpired)
  const step = data?.status === 'RESOLVED' ? 4 : data?.status !== 'APPROVED' ? 0
    : data.request_status === 'SYNCING' ? 3 : data.request_status === 'PENDING_EXECUTION' ? 1 : 2
  return <>
    <h1 id="learning-title" tabIndex={-1}>수정안 검토</h1>
    <a href={path}>검토함으로 돌아가기</a>
    {error && <p role="alert" className="error-notice">{error.message} 최신 상태 확인 전에는 결정할 수 없습니다.</p>}
    {!data && !error && <p role="status">수정안을 불러오고 있습니다.</p>}
    {data && data.id !== props.issueId.toLowerCase() && <p role="alert">요청한 이슈와 조회 결과가 다릅니다.</p>}
    {data && data.id === props.issueId.toLowerCase() && <>
      <section>
        <h2 className="status-label" role="status">{status(data)}</h2>
        <ol className="review-steps" aria-label="수정 진행 단계">
          {['수정안 검토', '수정 승인', '노트 적용', '적용 확인', '학습 여부 결정'].map((label, index) =>
            <li key={label} aria-current={index === step ? 'step' : undefined}>{label}</li>)}
        </ol>
        {(data.status === 'OPEN' || data.status === 'DEFERRED') && <p>근거와 교체 문구를 확인한 뒤 아래에서 승인하거나 이의를 제기하세요.</p>}
        {data.request_status === 'PENDING_EXECUTION' && <p>승인을 저장했습니다. Vault에서 정정 작업을 시작해 주세요.</p>}
        {data.request_status === 'APPLYING' && <p>Vault에 전달한 요청입니다. 작업 후 결과를 가져와 주세요.</p>}
        {data.request_status === 'COMPLETED' && <p>노트 적용을 확인했습니다. 아래에서 학습할 내용을 선택하세요.</p>}
        <details><summary>요청 정보</summary>{data.scope_key} · {data.issue_id} · 수정안 {data.revision} · 이슈 버전 {data.version}</details>
        {data.status === 'CONFLICT' && <p>새 원문에 맞는 수정안을 가져와 다시 승인해 주세요.</p>}
        {data.status === 'DISPUTED' && <p>새 수정안이 올 때까지 출제 차단이 유지됩니다.</p>}
        {data.request_status === 'FAILED_RETRYABLE' && <p>다음 Vault 작업에서 같은 요청 ID로 다시 시도할 수 있습니다.</p>}
        {data.request_status === 'SYNCING' && <p>Vault가 적용을 보고했습니다. 새 원문과 검증된 지식을 대조하고 있습니다.</p>}
        <p className="help">수정 승인과 적용 완료만으로 학습 범위에 추가되지 않습니다.</p>
      </section>
      <Proposal issue={data} />
      {data.status === 'RESOLVED' && data.request_status === 'COMPLETED' && !error &&
        <CorrectionStudy {...props} key={data.version} issue={data} />}
      <Decisions {...props} enabled={props.enabled && !error} issue={data} refresh={refresh} />
    </>}
  </>
}

export default function ReviewInbox(props: Props & { issueId?: string }) {
  return props.issueId ? <Detail {...props} issueId={props.issueId} /> : <Inbox {...props} />
}
