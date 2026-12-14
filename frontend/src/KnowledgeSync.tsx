import { useState } from 'react'
import { apiRequest, object, QuizRequestError, required } from './quiz-api'
import { knowledge, requestLabels } from './review-api'
import { useApiQuery } from './useApiQuery'

const types = { imports: '학습 자료', 'review-imports': '수정 제안', 'correction-results': '정정 결과' }
const states: Record<string, string> = {
  EMPTY: '첫 발행본 대기', SYNCING: '동기화 중', READY: '반영 완료', BLOCKED: '새 출제 중단',
}
type Props = { enabled: boolean; csrf: string; onExpired: () => void }
type Kind = keyof typeof types
type Scope = {
  scope_key: string; scope_id: string; vault_id: string; relative_dir: string; enabled: boolean
  configuration_version: number; sync_state: string; last_error_code: string | null; requires_new_revision: boolean
  head: null | { manifest_id: string; applied_at: string; import_id: string }
}
function scopes(value: unknown) {
  required(object(value) && Array.isArray(value.scopes))
  return value.scopes.map((s: unknown) => {
    required(object(s) && typeof s.scope_key === 'string' && /^[a-z][a-z0-9_]{0,31}$/.test(s.scope_key)
      && typeof s.scope_id === 'string' && typeof s.vault_id === 'string' && typeof s.relative_dir === 'string'
      && typeof s.enabled === 'boolean' && Number.isSafeInteger(s.configuration_version)
      && typeof s.sync_state === 'string' && Object.hasOwn(states, s.sync_state)
      && typeof s.requires_new_revision === 'boolean' && (s.last_error_code === null || typeof s.last_error_code === 'string')
      && (s.head === null || (object(s.head) && typeof s.head.manifest_id === 'string'
        && typeof s.head.import_id === 'string' && typeof s.head.applied_at === 'string')))
    return s as Scope
  })
}

function explain(code: string) {
  switch (code) {
    case 'MANIFEST_NOT_FOUND': return '발행본이 없습니다. ID와 발행 완료 여부를 확인하세요.'
    case 'HASH_MISMATCH': case 'EXPORT_INVALID': return '발행 파일이 손상됐거나 형식이 다릅니다. Vault에서 다시 발행하세요.'
    case 'REVISION_CONFLICT': return '현재 버전보다 새로운 발행본이 필요합니다.'
    case 'IMPORT_BUSY': return '다른 가져오기가 끝난 후 확인하세요.'
    default: return ''
  }
}

function ScopePanel({ scope, enabled, csrf, onExpired, refresh }: Props & { scope?: Scope; refresh: () => void }) {
  const [kind, setKind] = useState<Kind>('imports')
  const [name, setName] = useState('')
  const [notice, setNotice] = useState('')
  const [problem, setProblem] = useState('')
  const [busy, setBusy] = useState(false)
  const [found, setFound] = useState<Record<string, string | null>>()
  const locked = busy || !enabled
  const path = '/scopes/' + scope?.scope_key
  async function run(action: () => Promise<void>) {
    if (locked) return
    setBusy(true)
    setProblem('')
    setNotice('')
    try { await action() }
    catch (e) {
      if (e instanceof QuizRequestError) {
        if (e.status === 401) onExpired()
        setProblem(explain(e.code) || e.message)
      } else setProblem('처리 결과를 확인하지 못했습니다. 다시 요청하기 전에 반영 상태를 확인하세요.')
    } finally { setBusy(false); refresh() }
  }
  async function send(url: string, body: object, method = 'POST') {
    return apiRequest(knowledge + url, { method, headers: {
      'Content-Type': 'application/json', 'X-CSRF-Token': csrf,
    }, body: JSON.stringify(body) })
  }
  async function find() {
    setFound(undefined)
    const result = await apiRequest(knowledge + path + '/candidates')
    required(object(result) && result.configuration_version === scope?.configuration_version && object(result.candidates))
    const names: Record<string, string | null> = {}
    for (const key of Object.keys(types)) {
      const row = result.candidates[key]
      if (row === null) names[key] = null
      else {
        required(object(row))
        names[key] = typeof row.manifest_id === 'string' ? row.manifest_id : ''
      }
    }
    setFound(names)
  }
  async function details(id: string) {
    const result = await apiRequest(knowledge + '/imports/' + encodeURIComponent(id))
    required(object(result) && result.import_id === id && result.scope_key === scope?.scope_key
      && typeof result.manifest_id === 'string' && object(result.changes) && object(result.changes.claims))
    const { added, changed, deactivated } = result.changes.claims
    required([added, changed, deactivated].every(Number.isSafeInteger))
    setNotice(result.manifest_id + ' 반영 당시의 지식 변경 · 추가 ' + added + '개 · 수정 ' + changed
      + '개 · 제외 ' + deactivated + '개' + (result.follow_up_status === 'LEARNING_REPLAY_PENDING' ? ' · 학습 상태 계산 중' : ''))
  }
  async function receive() {
    if (!scope || !name.startsWith(scope.scope_key + '-') || !/^[a-z][a-z0-9_]{0,31}-[a-z0-9][a-z0-9_-]{0,94}$/.test(name)) {
      setProblem('해당 범위의 발행본 ID만 입력하세요. 경로와 확장자는 제외합니다.')
      return
    }
    const result = await send('/' + kind, { manifest_id: name })
    required(object(result))
    if (kind === 'imports') {
      required(result.manifest_id === name && (result.outcome === 'APPLIED' || result.outcome === 'NOOP'))
      setNotice(name + (result.outcome === 'APPLIED' ? ' 반영을 마쳤습니다.' : '은 이미 반영한 자료입니다.'))
    } else if (kind === 'review-imports') {
      required(typeof result.id === 'string')
      setNotice('수정 제안이 등록되어 있습니다. 검토함에서 내용을 확인하세요.')
    } else {
      required(typeof result.request_id === 'string' && typeof result.status === 'string' && Object.hasOwn(requestLabels, result.status))
      setNotice('정정 요청 ' + result.request_id + ' · ' + requestLabels[result.status as keyof typeof requestLabels])
    }
  }
  return <section>
    {scope && <>
      <h2>{scope.scope_key} · {scope.enabled ? states[scope.sync_state] : '사용 중지'}</h2>
      {scope.head ? <p>최근 반영 · {scope.head.manifest_id} · {new Date(scope.head.applied_at).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })} (서울)</p>
        : <p>아직 가져온 학습 자료가 없습니다.</p>}
      {scope.head && <button className="secondary" type="button" disabled={locked}
        onClick={() => void run(() => details(scope.head!.import_id))}>최근 반영 내역 보기</button>}
      {scope.requires_new_revision && <p>더 높은 버전의 지식 발행본을 가져오세요.</p>}
      {scope.last_error_code && <p>{explain(scope.last_error_code) || '마지막 동기화에 실패했습니다.'} ({scope.last_error_code})</p>}
      {scope.enabled && <form onSubmit={e => { e.preventDefault(); void run(receive) }}>
        <fieldset disabled={locked}>
          <button className="secondary" type="button" onClick={() => void run(find)}>최신 발행본 찾기</button>
          {found && <div className="sync-options">{(Object.keys(types) as Kind[]).map(key =>
            <div key={key}>{types[key]} · {found[key] ? <button className="secondary" type="button"
              onClick={() => { setKind(key); setName(found[key]!); setNotice(''); setProblem('') }}>{found[key]}</button>
              : found[key] === null ? '발행본 없음' : '파일 확인 필요'}</div>)}</div>}
          <label>가져올 종류<select value={kind} onChange={e => { setKind(e.target.value as Kind); setName(''); setNotice(''); setProblem('') }}>
            {Object.entries(types).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
          </select></label>
          <label>발행본 ID<input required autoComplete="off" placeholder={scope.scope_key + '-r42'} value={name}
            onChange={e => { setName(e.target.value); setNotice(''); setProblem('') }} /></label>
          {kind === 'imports' && <p className="help">잘못된 ID나 파일로 가져오기에 실패하면 정상 동기화까지 이 범위의 새 출제가 중단될 수 있습니다.</p>}
          <button disabled={!name}>{types[kind]} 가져오기</button>
        </fieldset>
      </form>}
    </>}
    {busy && <p role="status">처리 중입니다.</p>}
    {notice && <p role="status">{notice}</p>}
    {problem && <p className="error" role="alert">{problem}</p>}
    <details>
      <summary>{scope ? '범위 설정 변경' : '새 범위 등록'} · 고급</summary>
      <p>Vault에서 정한 식별자와 발행 폴더 아래의 상대 경로를 사용합니다. 경로를 바꾸려면 먼저 사용을 중지하세요.</p>
      {scope && <p>보관함 {scope.vault_id} · 범위 {scope.scope_id}</p>}
      <form onSubmit={e => {
        e.preventDefault()
        const fields = new FormData(e.currentTarget)
        void run(async () => {
          if (scope) await send(path, { expected_configuration_version: scope.configuration_version,
            enabled: fields.has('enabled'), relative_dir: fields.get('relative_dir') }, 'PATCH')
          else await send('/scopes', Object.fromEntries(fields))
          setNotice('범위 설정을 저장했습니다.')
        })
      }}>
        <fieldset disabled={locked}>
          {!scope && <>
            <label>범위 키<input name="scope_key" required placeholder="knowledge" /></label>
            <label>보관함 ID<input name="vault_id" required /></label>
            <label>범위 ID<input name="scope_id" required /></label>
          </>}
          <label>상대 경로<input name="relative_dir" required readOnly={scope?.enabled} defaultValue={scope?.relative_dir} /></label>
          {scope && <label className="choice"><input type="checkbox" name="enabled" defaultChecked={scope.enabled} />이 범위 사용</label>}
          <button className="secondary">범위 설정 저장</button>
        </fieldset>
      </form>
    </details>
  </section>
}

export default function KnowledgeSync(props: Props) {
  const query = useApiQuery(knowledge + '/scopes', scopes, props.enabled, props.onExpired)
  const controls = { ...props, enabled: props.enabled && !query.error, refresh: query.refresh }
  return <>
    <h1 id="learning-title" tabIndex={-1}>자료 동기화</h1>
    <p className="intro">Vault에서 발행한 학습 자료를 먼저 가져오세요. 최신 후보를 선택하거나 발행 결과에 나온 ID를 직접 입력할 수 있습니다.</p>
    <p>수정 제안과 정정 결과는 <a href="/knowledge/issues">검토함</a>에서 확인합니다. 노트 수정과 학습 승인은 별도로 진행합니다.</p>
    {query.error && <p role="alert">{query.error.message} <button className="secondary" onClick={query.refresh}>다시 확인</button></p>}
    {!query.data && !query.error && <p role="status">등록한 범위를 확인하고 있습니다.</p>}
    {query.data?.length === 0 && <p>등록한 범위가 없습니다. 발행 폴더와 연결하려면 새 범위를 등록하세요.</p>}
    {query.data?.map(scope => <ScopePanel key={scope.scope_key + ':' + scope.configuration_version} scope={scope} {...controls} />)}
    {query.data && <ScopePanel {...controls} />}
  </>
}
