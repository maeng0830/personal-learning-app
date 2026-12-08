import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent, MouseEvent, ReactNode } from 'react'
import {
  QuizRequestError, parseItemResult, parseReceipt, parseSession, parseSessionResult,
  parseToday, postQuiz, reasonText, statusText,
} from './quiz-api'
import type { Answer, ItemResult, QuizItem, QuizSession, Submission, createTodayEntry } from './quiz-api'
import { useQuizQuery } from './useQuizQuery'

export type LearningVisit = { path: string; id: number; today: ReturnType<typeof createTodayEntry> }
type Props = {
  visit: LearningVisit; csrf: string; enabled: boolean; navigate: (path: string) => void
  onExpired: () => void
}
function Link({ path, navigate, children }: { path: string; navigate: Props['navigate']; children: ReactNode }) {
  function open(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    navigate(path)
  }
  return <a href={path} onClick={open}>{children}</a>
}
function ErrorNotice({ error, refresh }: { error: Error | null; refresh: () => void }) {
  return error && <div className="error-notice" role="alert">
    <p>{error.message}</p><button type="button" className="secondary" onClick={refresh}>상태 다시 확인</button>
  </div>
}
function SessionSummary({ session }: { session: QuizSession }) {
  return <div className="session-summary">
    <p className="status-label">{session.progress === 'FAILED' && !session.published_at
      ? '문제를 준비하지 못해 종료' : statusText(session.progress)}</p>
    <dl className="metrics">
      <div><dt>풀 수 있는 문제</dt><dd>{session.valid_count}개</dd></div>
      <div><dt>제출</dt><dd>{session.answered_count}개</dd></div>
      <div><dt>채점 대기</dt><dd>{session.pending_grading_count}개</dd></div>
      <div><dt>최종 미채점</dt><dd>{session.ungraded_count}개</dd></div>
    </dl>
    {session.valid_count > 0 && <progress aria-label="답변 제출 진행률" value={session.answered_count} max={session.valid_count} />}
    {session.published_count > session.valid_count && <p className="help">근거가 바뀐 문제 {session.published_count - session.valid_count}개는 제외했습니다.</p>}
    {session.generation_status === 'PARTIAL' && <p className="help">준비된 문제만 공개했습니다. 오늘 추가 출제는 하지 않습니다.</p>}
    {session.progress === 'ABANDONED' && <p>날짜가 바뀌어 제출을 마쳤습니다. 이미 저장된 답변의 채점은 계속됩니다.</p>}
    {session.progress === 'NO_VALID_ITEMS' && <p>지금 풀 수 있는 문제가 없습니다. 무효 문항을 대신할 문제는 생성하지 않습니다.</p>}
  </div>
}

function TodayPage({ visit, csrf, enabled, navigate, onExpired }: Props) {
  const query = useQuizQuery('/today', parseToday, enabled, onExpired)
  const { refresh } = query
  const [entryError, setEntryError] = useState<Error | null>(null)
  const [entryDate, setEntryDate] = useState<string | null>(null)
  const [entryComplete, setEntryComplete] = useState(false)
  useEffect(() => {
    if (!enabled) return
    let live = true
    visit.today.open(csrf).then(value => {
      if (live) { setEntryDate(value.session_date); setEntryComplete(true); refresh() }
    }).catch(error => {
      if (live) {
        setEntryError(error instanceof Error ? error : new Error('문제 준비 상태를 다시 확인해 주세요.'))
        setEntryComplete(true)
        if (error instanceof QuizRequestError && error.status === 401) onExpired()
        refresh()
      }
    })
    return () => { live = false; visit.today.close() }
  }, [visit, csrf, enabled, onExpired, refresh])
  function refreshToday() { setEntryError(null); query.refresh() }
  const today = query.data
  return <>
    <h1 tabIndex={-1} id="learning-title">오늘의 학습</h1>
    <p className="intro">오늘 배운 것을 떠올리고, 내 말로 답해 보세요.</p>
    <ErrorNotice error={query.error ?? entryError} refresh={refreshToday} />
    {!today && !query.error && <p role="status">오늘의 학습 상태를 확인하고 있습니다.</p>}
    {today && <section aria-labelledby="today-heading" aria-busy={!entryComplete}>
      <h2 id="today-heading">{today.session_date} · 오늘의 문제</h2>
      {entryDate && entryDate !== today.session_date && <p role="status">날짜가 바뀌었습니다. 오늘 화면을 다시 열어 새 학습을 시작해 주세요.</p>}
      {today.learning_state.recovery_required && <p role="status">{reasonText('RECOVERY_REQUIRED')}</p>}
      {today.learning_state.pending && today.reason !== 'LEARNING_STATE_PENDING' &&
        <p role="status">학습 상태 계산 중입니다. 이전 답변은 보존되어 있습니다.</p>}
      {today.session ? <>
        <SessionSummary session={today.session} />
        {today.session.published_at ? <div className="actions">
          <Link path={`/quiz/${today.session.id}`} navigate={navigate}>문제 풀기</Link>
          <Link path={`/quiz/${today.session.id}/result`} navigate={navigate}>결과 보기</Link>
        </div> : <p role="status">{today.session.progress === 'PLANNED'
          ? '문제를 준비하고 있습니다. 이 화면은 상태만 확인하며 추가 생성을 요청하지 않습니다.'
          : today.session.progress === 'FAILED' ? '공개할 문항을 확보하지 못했습니다. 오늘은 추가 생성하지 않습니다.'
          : statusText(today.session.progress)}</p>}
      </> : <p>아직 오늘의 문제가 없습니다.</p>}
      {today.reason && reasonText(today.reason) &&
        !(today.learning_state.recovery_required && today.reason === 'RECOVERY_REQUIRED') &&
        <p role="status">{reasonText(today.reason)}</p>}
      {today.generation_action !== 'NONE' && <p className="help">준비 상태가 바뀌었으면 오늘 화면을 다시 열어 주세요.</p>}
      {!entryComplete && <p role="status">이번 진입의 준비 요청을 확인하고 있습니다.</p>}
      <button type="button" className="secondary" disabled={!entryComplete} onClick={() => navigate('/today')}>오늘 다시 열기</button>
    </section>}
  </>
}

function ResultDetails({ result, availability }: { result: ItemResult; availability: string }) {
  const answer = result.answer.format === 'MCQ' ? result.answer.choice_id : result.answer.text
  const invalid = availability === 'INVALIDATED' || result.availability === 'INVALIDATED'
  return <div className="answer-result" aria-label="저장된 답변과 결과">
    <p className="status-label">답변 저장됨 · {statusText(invalid ? 'INVALIDATED' : result.grading_status)}</p>
    <dl><dt>내 답변</dt><dd className="preserve-lines">{answer}</dd><dt>제출한 확신도</dt><dd>{result.confidence} / 4</dd></dl>
    {invalid ? <p>학습 근거가 바뀌어 제외한 문제입니다. 원래 답변은 보존하며 점수·정답·해설은 표시하지 않습니다.</p> : <>
      {(availability !== 'AVAILABLE' || result.availability !== 'AVAILABLE') &&
        <p role="status">현재 근거를 확인하는 중입니다. 수락 당시의 결과는 보존합니다.</p>}
      <p>점수: {result.score === null
        ? ['PENDING', 'RETRY_WAIT', 'BLOCKED_BY_RECOVERY'].includes(result.grading_status) ? '채점 대기 중' : '최종 미채점'
        : `${result.score} / ${result.max_score}점`}</p>
      {result.feedback && <p className="preserve-lines">{result.feedback}</p>}
      {Boolean(result.error_claims?.length) && <div><p>채점에서 다시 확인하도록 제안한 부분</p>
        <ul>{result.error_claims?.map((claim, index) => <li key={index}>{claim}</li>)}</ul></div>}
      {result.reason && <p>{result.grading_status === 'UNCERTAIN' ? result.reason : reasonText(result.reason)}</p>}
      {result.correct_choice_id && <p>정답 보기: {result.correct_choice_id}</p>}
      {result.rubric && <details><summary>채점 기준과 예시 답변</summary>
        <ul>{result.rubric.criteria.map(point => <li key={point.criterion_id}>
          {point.description} ({point.points}점)
          {result.assessments?.filter(a => a.criterion_id === point.criterion_id).map(a =>
            <p key={a.criterion_id}>{a.awarded_points}점 · {a.feedback}</p>)}
        </li>)}</ul><p className="preserve-lines">{result.rubric.example_answer}</p>
      </details>}
      {result.explanation && <details><summary>해설과 학습 근거</summary>
        <p className="preserve-lines">{result.explanation}</p>
        <ul>{result.claims?.map(claim => <li key={claim.claim_id} className="preserve-lines">{claim.statement}
          <p className="help">기술: {claim.qualifiers.technology} · 버전/범위: {claim.qualifiers.version_scope}
            {' · '}적용 상황: {claim.qualifiers.context}</p></li>)}</ul>
      </details>}
    </>}
    <p className="help">{statusText(invalid ? 'EXCLUDED' : result.learning_status)}
      {!invalid && result.learning_status === 'PENDING' && ' · 학습 상태에 반영하고 있습니다.'}</p>
  </div>
}

function QuestionCard({ item, csrf, enabled, canAnswer, readOnly, onExpired, refresh, invalidated, onInvalidated }: {
  item: QuizItem; csrf: string; enabled: boolean; canAnswer: boolean; readOnly: boolean
  onExpired: () => void; refresh: () => void; invalidated: boolean; onInvalidated: (id: string) => void
}) {
  const [choice, setChoice] = useState('')
  const [text, setText] = useState('')
  const [confidence, setConfidence] = useState<number | null>(null)
  const [frozen, setFrozen] = useState<Submission | null>(null)
  const [phase, setPhase] = useState<'editing' | 'saving' | 'uncertain' | 'saved'>('editing')
  const [message, setMessage] = useState('')
  const active = useRef(false)
  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])
  const observeResult = useCallback((value: ItemResult) => {
    if (value.availability === 'INVALIDATED') onInvalidated(item.id)
  }, [item.id, onInvalidated])
  const result = useQuizQuery(`/items/${item.id}/result`, parseItemResult,
    enabled && (item.answered || phase === 'saved' || phase === 'uncertain'), onExpired, observeResult)
  const confirmed = item.answered || phase === 'saved' || result.data !== null
  const availability = invalidated || result.data?.availability === 'INVALIDATED' ? 'INVALIDATED' : item.availability
  const available = availability === 'AVAILABLE'
  const length = Array.from(text.trim()).length
  const valid = confidence !== null && (item.format === 'MCQ' ? choice !== '' : length > 0 && length <= 4000)
  const locked = !enabled || !canAnswer || !available || frozen !== null || phase === 'saving'

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!enabled || !canAnswer || !available || phase === 'saving' || confirmed || (!frozen && !valid)) return
    const answer: Answer = item.format === 'MCQ' ? { format: 'MCQ', choice_id: choice }
      : { format: 'SUBJECTIVE', text: text.trim() }
    const payload = frozen ?? { submission_key: crypto.randomUUID(), question_version: item.question_version,
      answer, confidence: confidence! }
    const wasUncertain = phase === 'uncertain'
    setFrozen(payload)
    setPhase('saving')
    setMessage('')
    try {
      parseReceipt(await postQuiz(`/items/${item.id}/answers`, csrf, payload))
      if (!active.current) return
      setPhase('saved')
      refresh()
      result.refresh()
    } catch (error) {
      if (!active.current) return
      setPhase('uncertain')
      setMessage(error instanceof Error ? error.message : '저장 여부를 확인하지 못했습니다. 같은 답변으로 다시 시도해 주세요.')
      if (error instanceof QuizRequestError) {
        if (error.status === 401) onExpired()
        if (error.status === 422 && !wasUncertain) { setFrozen(null); setPhase('editing') }
      }
      refresh()
      result.refresh()
    }
  }
  return <article className="question-card" aria-labelledby={`question-${item.id}`}>
    <p className="eyebrow">{item.slot_no}번 · {item.format === 'MCQ' ? '객관식' : '주관식'}</p>
    <h2 id={`question-${item.id}`} className="preserve-lines">{available ? item.question : '현재 사용할 수 없는 문제'}</h2>
    {!available && <p role="status">{availability === 'INVALIDATED'
      ? '학습 근거가 바뀌어 이 문제는 제외했습니다.' : '근거를 확인하는 동안 새 답변을 잠시 받지 않습니다.'}</p>}
    {confirmed ? <>
      {!result.data && <p role="status">답변이 저장되었습니다. 결과를 확인하고 있습니다.</p>}
      <ErrorNotice error={result.error} refresh={result.refresh} />
      {result.data && <ResultDetails result={result.data} availability={availability} />}
    </> : readOnly ? <p>제출하지 않은 문제입니다.</p> : <>
      {!canAnswer && <p>지금은 새 답변을 제출할 수 없습니다. 저장된 답변은 유지됩니다.</p>}
      <form onSubmit={event => { void save(event) }} aria-label={`${item.slot_no}번 답변`} aria-busy={phase === 'saving'}>
        <fieldset disabled={locked}><legend>내 답변</legend>
          {item.format === 'MCQ' ? item.choices?.map(option => <label className="choice" key={option.choice_id}>
            <input type="radio" name={`answer-${item.id}`} value={option.choice_id} checked={choice === option.choice_id}
              onChange={() => setChoice(option.choice_id)} required />
            <span>{option.choice_id}. {option.text}</span>
          </label>) : <>
            <label htmlFor={`answer-${item.id}`}>내 말로 설명해 주세요</label>
            <textarea id={`answer-${item.id}`} value={text} onChange={event => setText(event.target.value)} rows={5}
              required aria-describedby={`length-${item.id}`} />
            <p className="help" id={`length-${item.id}`}>{length} / 4,000자 · 앞뒤 공백은 제외합니다.</p>
          </>}
        </fieldset>
        <fieldset disabled={locked}><legend>답변 확신도</legend>
          <p className="help">내 답이 맞다고 생각하는 정도입니다. 채점 점수와 별개로 복습 우선순위에 활용합니다.</p>
          <div className="confidence-options">{['많이 불확실', '조금 불확실', '대체로 확신', '매우 확신'].map((label, index) =>
            <label className="choice" key={label}><input type="radio" name={`confidence-${item.id}`}
              value={index + 1} checked={confidence === index + 1} onChange={() => setConfidence(index + 1)} required />
              <span>{index + 1} · {label}</span></label>)}</div>
        </fieldset>
        {message && <p className="error" role="alert">{message}</p>}
        {phase === 'uncertain' && <div className="uncertain-note" role="status">
          <p>저장 여부를 확인하고 있습니다. 입력을 고정했으며 다시 보내도 같은 답변으로 처리합니다.</p>
          <button type="button" className="secondary" onClick={result.refresh}>저장 상태 확인</button>
        </div>}
        <button type="submit" disabled={!enabled || !canAnswer || !available || phase === 'saving' || (!frozen && !valid)}>
          {phase === 'saving' ? '저장 중…' : frozen ? '같은 답변 다시 보내기' : '답변 제출'}
        </button>
      </form>
    </>}
  </article>
}

function SessionPage(props: Props & { sessionId: string; results: boolean }) {
  const { enabled, sessionId, results, onExpired, navigate, csrf } = props
  const session = useQuizQuery(`/sessions/${sessionId}`, parseSession, enabled, onExpired)
  const summary = useQuizQuery(`/sessions/${sessionId}/result`, parseSessionResult, enabled && results, onExpired)
  const [invalidated, setInvalidated] = useState<Set<string>>(() => new Set())
  const onInvalidated = useCallback((id: string) => {
    setInvalidated(previous => previous.has(id) ? previous : new Set(previous).add(id))
  }, [])
  const data = session.data
  // 서로 다른 조회 시점의 집계를 섞어 무효 문항의 점수를 재노출하지 않습니다.
  const consistent = data && summary.data &&
    !data.items?.some(item => invalidated.has(item.id) && item.availability !== 'INVALIDATED') &&
    (['progress', 'published_count', 'valid_count', 'answered_count', 'pending_grading_count', 'ungraded_count'] as const)
      .every(field => data[field] === summary.data![field])
  const canAnswer = enabled && !session.error && data !== null && data.published_at !== null &&
    !['ABANDONED', 'FAILED', 'NO_VALID_ITEMS', 'COMPLETED', 'COMPLETED_WITH_UNGRADED'].includes(data.progress)
  return <>
    <h1 tabIndex={-1} id="learning-title">{results ? '학습 결과' : '오늘의 문제 풀기'}</h1>
    <div className="actions">
      <Link path="/today" navigate={navigate}>오늘 화면</Link>
      <Link path={`/quiz/${sessionId}${results ? '' : '/result'}`} navigate={navigate}>{results ? '풀이 화면' : '결과 모아 보기'}</Link>
    </div>
    <ErrorNotice error={session.error} refresh={session.refresh} />
    {!data && !session.error && <p role="status">학습 내용을 확인하고 있습니다.</p>}
    {data && <>
      <section aria-label="학습 진행"><p className="help">{data.session_date}</p><SessionSummary session={data} />
        {!data.published_at && <p role="status">문제가 아직 공개되지 않았습니다. 오늘 화면에서 준비 상태를 확인해 주세요.</p>}
      </section>
      {results && <section aria-labelledby="total-heading"><h2 id="total-heading">결과 요약</h2>
        <ErrorNotice error={summary.error} refresh={summary.refresh} />
        {summary.data && consistent ? <>
          <p className="score-total">{summary.data.total_max_score === null ? '합산할 채점 점수가 없습니다.'
            : `${summary.data.total_score} / ${summary.data.total_max_score}점`}</p>
          <p className="help">미채점·제외 문항은 점수와 분모에 포함하지 않습니다.</p>
          <p>{summary.data.unanswered_count}개 미제출 · {summary.data.ungraded_count}개 최종 미채점</p>
          {summary.data.learning_pending && <p role="status">학습 상태를 반영하고 있습니다.</p>}
          {summary.data.recovery_required && <p role="status">{reasonText('RECOVERY_REQUIRED')}</p>}
        </> : !summary.error && <p role="status">최신 결과를 확인하고 있습니다.</p>}
      </section>}
      <div className="question-list">{data.items?.map(item => <QuestionCard key={item.id} item={item} csrf={csrf}
        enabled={enabled} canAnswer={canAnswer} readOnly={results} onExpired={onExpired} refresh={session.refresh}
        invalidated={invalidated.has(item.id)} onInvalidated={onInvalidated} />)}</div>
    </>}
  </>
}

export default function QuizLearning(props: Props) {
  const { visit } = props
  const match = /^\/quiz\/([0-9a-f-]{36})(\/result)?$/i.exec(visit.path)
  useEffect(() => { document.getElementById('learning-title')?.focus() }, [visit.id])
  return <div className="learning-content">
    {visit.path === '/today' ? <TodayPage {...props} />
      : match ? <SessionPage {...props} sessionId={match[1]} results={Boolean(match[2])} />
      : <><h1 id="learning-title" tabIndex={-1}>화면을 찾지 못했습니다.</h1>
        <Link path="/today" navigate={props.navigate}>오늘 화면으로 이동</Link></>}
  </div>
}
