import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import {
  QuizRequestError, parseItemResult, parseReceipt, parseSession, parseSessionResult,
  parseToday, parseHistory, parseLearningSummary, postQuiz, reasonText, statusText,
} from './quiz-api'
import type { Answer, ItemResult, LearningUnitSummary, QuizItem, QuizSession, Submission, createTodayEntry } from './quiz-api'
import Help from './Help'
import QuizText, { InlineCode } from './QuizText'
import { Link } from './Navigation'
import KnowledgeSync from './KnowledgeSync'
import ReviewInbox from './ReviewInbox'
import LlmUsage from './LlmUsage'
import LlmSettings from './LlmSettings'
import { useApiQuery } from './useApiQuery'

export type LearningVisit = { path: string; id: number; today: ReturnType<typeof createTodayEntry> }
type Props = {
  visit: LearningVisit; csrf: string; enabled: boolean; navigate: (path: string) => void
  onExpired: () => void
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
    {session.valid_count > 0 && <>
      <p>총 {session.valid_count}문제 중 {session.answered_count}문제 제출</p>
      <progress aria-label="답변 제출 진행률" value={session.answered_count} max={session.valid_count} />
    </>}
    {session.pending_grading_count > 0 && <p>저장된 답변 {session.pending_grading_count}개를 채점하고 있습니다.</p>}
    {session.ungraded_count > 0 && <p>답변 {session.ungraded_count}개는 점수를 확정하지 못했습니다. 0점으로 처리하지 않습니다.</p>}
    {session.published_count > session.valid_count && <p className="help">근거가 바뀐 문제 {session.published_count - session.valid_count}개는 제외했습니다.</p>}
    {session.generation_status === 'PARTIAL' && <p className="help">준비된 문제만 공개한 날입니다.</p>}
    {session.progress === 'ABANDONED' && <p>이 날짜의 답변 제출 기한이 지났습니다.</p>}
    {session.progress === 'NO_VALID_ITEMS' && <p>모든 문제가 제외되어 새로 제출할 수 없습니다.</p>}
  </div>
}

function TodayPage({ visit, csrf, enabled, navigate, onExpired }: Props) {
  const query = useApiQuery('/api/v1/quiz/today', parseToday, enabled, onExpired)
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
  const session = today?.session
  const published = session?.published_at
  const failed = session?.progress === 'FAILED' && !published
  const remaining = session ? session.valid_count - session.answered_count : 0
  const canStart = today && !query.error && !entryError && today.generation_action !== 'NONE'
  const reason = today?.reason
  const settings = ['KEY_UNAVAILABLE', 'NOT_CONFIGURED', 'PRICE_UNAVAILABLE', 'BUDGET_UNAVAILABLE',
    'COST_RECONCILIATION_REQUIRED'].includes(reason ?? '')
  const title = failed ? '오늘은 문제를 만들지 못했어요'
    : published && session ? !session.valid_count ? '풀 수 있는 문제가 없어요'
      : !remaining ? session.pending_grading_count ? '답변을 모두 저장했어요' : '오늘의 학습을 마쳤어요'
      : session.answered_count ? remaining + '문제가 남았어요' : '오늘은 ' + remaining + '문제를 풀어볼까요?'
    : settings ? '출제 설정을 확인해 주세요'
    : reason ? '지금은 문제를 준비할 수 없어요'
    : canStart && entryComplete ? '문제 준비를 시작할 수 있어요' : '오늘의 문제를 만들고 있어요'
  return <>
    <div className="page-title"><h1 tabIndex={-1} id="learning-title">오늘의 학습</h1>
      {today && <time>{today.session_date}</time>}</div>
    <ErrorNotice error={query.error ?? entryError} refresh={refreshToday} />
    {!today && !query.error && <p role="status">오늘의 학습 상태를 확인하고 있습니다.</p>}
    {today && <>
      {entryDate && entryDate !== today.session_date && <p role="status">날짜가 바뀌었습니다. 오늘 화면을 다시 열어 새 학습을 시작해 주세요.</p>}
      <section className={'today-banner' + (failed || settings ? ' notice' : '')} aria-labelledby="today-heading" aria-busy={!entryComplete}>
        <div>
          <strong>{failed ? '오늘 출제 종료' : published ? '오늘의 복습' : reason ? '준비 상태 확인' : '오늘의 문제'}</strong>
          <h2 id="today-heading" aria-live="polite">{title}</h2>
          {failed ? <p>오늘은 추가로 출제하지 않습니다. 내일 0시(한국 시간)부터 다시 시작할 수 있어요.</p>
            : published && session ? <p>{session.valid_count}문제 중 {session.answered_count}문제 제출
              {session.pending_grading_count > 0 && ' · ' + session.pending_grading_count + '문제 채점 중'}
              {session.ungraded_count > 0 && ' · ' + session.ungraded_count + '문제 미채점'}</p>
            : !reason && !canStart && <p>준비가 끝나면 여기에 표시됩니다.</p>}
          {today.learning_state.recovery_required && <p role="status">{reasonText('RECOVERY_REQUIRED')}</p>}
          {today.learning_state.pending && reason !== 'LEARNING_STATE_PENDING' &&
            <p role="status">학습 상태 계산 중입니다. 이전 답변은 보존되어 있습니다.</p>}
          {reason && !failed && reasonText(reason) && reason !== 'RECOVERY_REQUIRED' &&
            <p role="status">{reasonText(reason)}</p>}
          {published && session ? <div className="actions">
            {remaining > 0 && <Link path={`/quiz/${session.id}`} navigate={navigate}>{session.answered_count ? '이어서 풀기' : '문제 풀기'}</Link>}
            <Link path={`/quiz/${session.id}/result`} navigate={navigate}>결과 보기</Link>
          </div> : canStart && entryComplete ? <>
            <p>시작하면 AI 사용 비용이 발생할 수 있어요.</p>
            <button type="button" onClick={() => navigate('/today')}>{today.generation_action === 'RESUME' ? '준비 계속하기' : '문제 준비 시작'}</button>
          </> : <div className="actions">
            {settings || failed ? <Link path="/settings/llm" navigate={navigate}>LLM 설정 확인</Link>
              : reason && <Link path="/help" navigate={navigate}>사용 가이드 보기</Link>}
            <Link path="/history" navigate={navigate}>이전 학습 보기</Link>
          </div>}
        </div>
      </section>
      {session?.generation_status === 'PARTIAL' && <p>준비된 문제만 공개했습니다. 오늘 추가 출제는 하지 않습니다.</p>}
      {published && session && !query.error && !today.learning_state.recovery_required &&
        <TodayQuestions key={session.id} session={session} enabled={enabled} onExpired={onExpired} navigate={navigate} />}
    </>}
  </>
}

function TodayQuestions({ session, enabled, onExpired, navigate }: Pick<Props, 'enabled' | 'onExpired' | 'navigate'> & { session: QuizSession }) {
  const query = useApiQuery(`/api/v1/quiz/sessions/${session.id}`, parseSession, enabled, onExpired)
  if (query.error) return <ErrorNotice error={query.error} refresh={query.refresh} />
  const items = query.data?.items
  if (!items?.length || query.data?.valid_count !== session.valid_count) return null
  return <section className="today-list"><h2>오늘의 문제</h2>
    {items.map(item => <Link key={item.id} path={`/quiz/${session.id}?item=${item.id}`} navigate={navigate}>
      <span>{item.slot_no}</span>
      <span><InlineCode text={item.question?.replace(/^```[\w.+-]*[ \t]*$/gm, '') ?? '지금은 사용할 수 없는 문제입니다.'} /></span>
      <small>{item.availability === 'INVALIDATED' ? '제외' : item.answered ? '제출 완료' : item.format === 'MCQ' ? '객관식' : '주관식'}</small>
    </Link>)}
  </section>
}

const letters = ['A', 'B', 'C', 'D']

function ResultDetails({ result, availability, choices }: {
  result: ItemResult; availability: string; choices: QuizItem['choices']
}) {
  const invalid = availability === 'INVALIDATED' || result.availability === 'INVALIDATED'
  function choiceText(id: string, number?: number) {
    const visible = !invalid && availability === 'AVAILABLE' && result.availability === 'AVAILABLE'
    const index = visible && choices ? choices.findIndex(c => c.choice_id === id) : -1
    if (index >= 0 && choices) return <>{letters[index]}. <InlineCode text={choices[index].text} /></>
    return number ? letters[number - 1] : '보기 확인 불가'
  }
  const answer = result.answer.format === 'MCQ'
    ? choiceText(result.answer.choice_id, result.answer_choice_number) : result.answer.text
  return <div className="answer-result" aria-label="저장된 답변과 결과">
    <p className="status-label">답변 저장됨 · {statusText(invalid ? 'INVALIDATED' : result.grading_status)}</p>
    {!invalid && result.score !== null && result.max_score !== null &&
      <strong className={result.score === result.max_score ? 'correct' : 'incorrect'}>
        {result.score === result.max_score ? '정답' : result.score > 0 ? '부분 정답' : '오답'}
      </strong>}
    <dl><dt>내 답변</dt><dd className="preserve-lines">{answer}</dd><dt>제출한 확신도</dt><dd>{result.confidence} / 4</dd></dl>
    {invalid ? <p>학습 근거가 바뀌어 제외한 문제입니다. 원래 답변은 보존하며 점수·정답·해설은 표시하지 않습니다.</p> : <>
      {(availability !== 'AVAILABLE' || result.availability !== 'AVAILABLE') &&
        <p role="status">현재 근거를 확인하는 중입니다. 수락 당시의 결과는 보존합니다.</p>}
      <p>점수: {result.score === null
        ? ['PENDING', 'RETRY_WAIT', 'BLOCKED_BY_RECOVERY'].includes(result.grading_status) ? '채점 대기 중' : '최종 미채점'
        : `${result.score} / ${result.max_score}점`}</p>
      {result.correct_choice_id && <p>정답 보기: {choiceText(result.correct_choice_id, result.correct_choice_number)}</p>}
      {result.feedback && result.feedback !== result.explanation && <QuizText text={result.feedback} />}
      {Boolean(result.error_claims?.length) && <div><p>채점에서 다시 확인하도록 제안한 부분</p>
        <ul>{result.error_claims?.map((claim, index) => <li key={index}>{claim}</li>)}</ul></div>}
      {result.reason && <p>{result.grading_status === 'UNCERTAIN' ? result.reason : reasonText(result.reason)}</p>}
      {result.rubric && <details><summary>채점 기준과 예시 답변</summary>
        <ul>{result.rubric.criteria.map(point => <li key={point.criterion_id}>
          <InlineCode text={point.description} /> ({point.points}점)
          {result.assessments?.filter(a => a.criterion_id === point.criterion_id).map(a =>
            <p key={a.criterion_id}>{a.awarded_points}점 · <InlineCode text={a.feedback} /></p>)}
        </li>)}</ul><QuizText text={result.rubric.example_answer} />
      </details>}
      {result.explanation && <div className="quiz-explanation"><h3>해설</h3>
        <QuizText text={result.explanation} />
      </div>}
      {Boolean(result.claims?.length) && <details><summary>학습 근거</summary>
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
  const result = useApiQuery(`/api/v1/quiz/items/${item.id}/result`, parseItemResult,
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
    <h2 tabIndex={-1} id={`question-${item.id}`}>{available
      ? `${item.slot_no}번 · ${item.format === 'MCQ' ? '객관식' : '주관식'}` : '현재 사용할 수 없는 문제'}</h2>
    {available && item.question && <QuizText text={item.question} />}
    {!available && <p role="status">{availability === 'INVALIDATED'
      ? '학습 근거가 바뀌어 이 문제는 제외했습니다.' : '근거를 확인하는 동안 새 답변을 잠시 받지 않습니다.'}</p>}
    {confirmed ? <>
      {!result.data && <p role="status">답변이 저장되었습니다. 결과를 확인하고 있습니다.</p>}
      <ErrorNotice error={result.error} refresh={result.refresh} />
      {result.data && <ResultDetails result={result.data} availability={availability} choices={item.choices} />}
    </> : readOnly ? <p>제출하지 않은 문제입니다.</p> : <>
      {!canAnswer && <p>지금은 새 답변을 제출할 수 없습니다. 저장된 답변은 유지됩니다.</p>}
      <form onSubmit={event => { void save(event) }} aria-label={`${item.slot_no}번 답변`} aria-busy={phase === 'saving'}>
        <fieldset disabled={locked}><legend>내 답변</legend>
          {item.format === 'MCQ' ? item.choices?.map((option, index) => <label className="choice" key={option.choice_id}>
            <input type="radio" name={`answer-${item.id}`} value={option.choice_id} checked={choice === option.choice_id}
              onChange={() => setChoice(option.choice_id)} required />
            <span>{letters[index]}. <InlineCode text={option.text} /></span>
          </label>) : <>
            <label htmlFor={`answer-${item.id}`}>내 말로 설명해 주세요</label>
            <textarea id={`answer-${item.id}`} value={text} onChange={event => setText(event.target.value)} rows={5}
              required aria-describedby={`length-${item.id}`} />
            <p className="help" id={`length-${item.id}`}>{length} / 4,000자 · 앞뒤 공백은 제외합니다.</p>
          </>}
        </fieldset>
        <fieldset disabled={locked}><legend>내 답이 맞다고 얼마나 확신하나요?</legend>
          <p className="help">점수에는 영향을 주지 않고, 복습 순서를 정할 때 참고해요.</p>
          <div className="confidence-options">{['많이 불확실', '조금 불확실', '대체로 확신', '매우 확신'].map((label, index) =>
            <label className="choice" key={label}><input type="radio" name={`confidence-${item.id}`}
              value={index + 1} checked={confidence === index + 1} onChange={() => setConfidence(index + 1)} required />
              <span>{index + 1} · {label}</span></label>)}</div>
        </fieldset>
        {message && <p className="error" role="alert">{message}</p>}
        {phase === 'uncertain' && <div className="uncertain-note" role="status">
          <p>제출한 내용을 그대로 보관하고 있어요. 먼저 저장 상태를 확인하세요. 다시 보낼 때도 같은 답변으로 처리합니다.</p>
          <button type="button" className="secondary" onClick={result.refresh}>저장 상태 확인</button>
        </div>}
        {phase === 'editing' && <p className="help">{valid ? '제출한 답변은 수정할 수 없습니다.' : '답변과 확신도를 모두 입력해 주세요.'}</p>}
        <button type="submit" disabled={!enabled || !canAnswer || !available || phase === 'saving' || (!frozen && !valid)}>
          {phase === 'saving' ? '저장 중…' : frozen ? '같은 답변 다시 보내기' : '답변 제출'}
        </button>
      </form>
    </>}
  </article>
}

function Questions({ items, results, invalidated, onInvalidated, canAnswer, refresh, csrf, enabled, onExpired, navigate, visit, sessionId }:
  Props & { items: QuizItem[]; results: boolean; invalidated: Set<string>; onInvalidated: (id: string) => void
    canAnswer: boolean; refresh: () => void; sessionId: string }) {
  const remaining = items.filter(item => !item.answered && item.availability === 'AVAILABLE' && !invalidated.has(item.id))
  const [selected, setSelected] = useState(() => {
    const requested = new URLSearchParams(visit.path.split('?')[1]).get('item')
    return (items.find(item => item.id === requested) ?? remaining[0] ?? items[0]).id
  })
  const previous = useRef(selected)
  useLayoutEffect(() => {
    if (selected === previous.current) return
    previous.current = selected
    document.getElementById('question-' + selected)?.focus({ preventScroll: true })
    window.scrollTo(0, 0)
  }, [selected])
  const index = items.findIndex(item => item.id === selected)
  const next = remaining.find(item => items.indexOf(item) > index) ?? remaining.find(item => item.id !== selected)
  return <>
    {!results && <nav className="steps" aria-label="문제 이동">{items.map(item =>
      <button key={item.id} aria-current={item.id === selected ? 'step' : undefined}
        onClick={() => setSelected(item.id)}>{item.slot_no}번
        {item.availability === 'INVALIDATED' || invalidated.has(item.id) ? ' 제외' : item.answered ? ' 완료' : ''}
      </button>)}</nav>}
    <div className="question-list">{items.map(item => <div key={item.id} hidden={!results && item.id !== selected}>
      <QuestionCard item={item} csrf={csrf} enabled={enabled} canAnswer={canAnswer} readOnly={results}
        onExpired={onExpired} refresh={refresh} invalidated={invalidated.has(item.id)} onInvalidated={onInvalidated} />
      {!results && item.answered && <div className="question-next">
        {next && canAnswer ? <button onClick={() => setSelected(next.id)}>다음 문제 →</button>
          : <Link path={`/quiz/${sessionId}/result`} navigate={navigate}>전체 결과 보기 →</Link>}
      </div>}
    </div>)}</div>
  </>
}

function SessionPage(props: Props & { sessionId: string; results: boolean }) {
  const { enabled, sessionId, results, onExpired, navigate } = props
  const session = useApiQuery(`/api/v1/quiz/sessions/${sessionId}`, parseSession, enabled, onExpired)
  const summary = useApiQuery(`/api/v1/quiz/sessions/${sessionId}/result`, parseSessionResult, enabled && results, onExpired)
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
      <div className="session-progress">{data.session_date} · {data.valid_count}문제 중 {data.answered_count}문제 제출
        {data.progress === 'ABANDONED' && <p>날짜가 바뀌어 제출을 마쳤습니다. 이미 저장된 답변의 채점은 계속됩니다.</p>}
        {!data.published_at && <p role="status">{data.progress === 'FAILED'
          ? '출제가 종료되어 공개된 문제가 없습니다.' : '문제가 아직 공개되지 않았습니다.'}</p>}
      </div>
      {results && <section aria-labelledby="total-heading"><h2 id="total-heading">결과 요약</h2>
        <ErrorNotice error={summary.error} refresh={summary.refresh} />
        {summary.data && consistent ? <>
          <p className="score-total">{summary.data.total_max_score === null ? '합산할 채점 점수가 없습니다.'
            : `${summary.data.total_score} / ${summary.data.total_max_score}점`}</p>
          <p>{summary.data.graded_count}문제 채점 완료 · {summary.data.pending_grading_count}문제 채점 대기</p>
          <p className="help">미채점·제외 문항은 점수와 분모에 포함하지 않습니다.</p>
          <p>{summary.data.unanswered_count}개 미제출 · {summary.data.ungraded_count}개 최종 미채점</p>
          {summary.data.learning_pending && <p role="status">학습 상태를 반영하고 있습니다.</p>}
          {summary.data.recovery_required && <p role="status">{reasonText('RECOVERY_REQUIRED')}</p>}
        </> : !summary.error && <p role="status">최신 결과를 확인하고 있습니다.</p>}
      </section>}
      {data.items && data.items.length > 0 && <Questions {...props} items={data.items} invalidated={invalidated}
        onInvalidated={onInvalidated} canAnswer={canAnswer} refresh={session.refresh} />}
      {results && <div className="actions"><Link path="/learning" navigate={navigate}>다음 복습 확인 →</Link></div>}
    </>}
  </>
}

function HistoryPage({ search, enabled, onExpired, navigate }: Props & { search: string }) {
  const query = useApiQuery(`/api/v1/quiz/history${search}`, parseHistory, enabled, onExpired)
  const data = query.data
  function nextPage(cursor: string) {
    const params = new URLSearchParams(search)
    params.set('cursor', cursor)
    navigate(`/history?${params.toString()}`)
  }
  return <>
    <h1 tabIndex={-1} id="learning-title">학습 이력</h1>
    <p className="intro">날짜를 골라 문제를 다시 읽거나 결과에서 저장한 답변과 해설을 확인하세요.</p>
    <ErrorNotice error={query.error} refresh={query.refresh} />
    {!data && !query.error && <p role="status">학습 이력을 확인하고 있습니다.</p>}
    {search && <Link path="/history" navigate={navigate}>최신 이력으로 이동</Link>}
    {data?.items.length === 0 && <p>아직 학습 이력이 없습니다.</p>}
    <div className="question-list">{data?.items.map(session => <article className="question-card" key={session.id}>
      <h2>{session.session_date}</h2><SessionSummary session={session} />
      {session.published_at ? <div className="actions">
        <Link path={`/quiz/${session.id}`} navigate={navigate}>{session.session_date} 풀이 보기</Link>
        <Link path={`/quiz/${session.id}/result`} navigate={navigate}>{session.session_date} 결과 보기</Link>
      </div> : <p className="help">공개된 문제가 없는 이력입니다.</p>}
    </article>)}</div>
    {data?.next_cursor && <button type="button" className="secondary" disabled={!enabled || Boolean(query.error)}
      onClick={() => nextPage(data.next_cursor!)}>이전 이력 보기</button>}
  </>
}

const objectiveNames: Record<string, string> = {
  RECALL: '회상', UNDERSTAND: '이해', COMPARE: '비교', APPLY: '적용', ANALYZE: '분석',
}
function UnitList({ title, units, limit }: { title: string; units: LearningUnitSummary[]; limit: number }) {
  return <section aria-label={title}>
    <h2>{title}</h2>
    {units.length === limit && <p className="help">최대 {limit}개를 표시합니다.</p>}
    {units.length === 0 ? <p>아직 해당하는 내용이 없습니다.</p> : <ul className="learning-units">{units.map(unit =>
      <li key={JSON.stringify([unit.vault_id, unit.concept_id, unit.objective])}>
        <h3>{unit.title} · {objectiveNames[unit.objective] ?? unit.objective}</h3>
        <details><summary>학습 기록 상세</summary>
          <p>보관함 ID {unit.vault_id} · 개념 ID {unit.concept_id}</p>
          {unit.theta !== null && <p>숙련도 {unit.theta.toFixed(3)} (−3~3) · 반영된 답변 {unit.effective_answer_count}개</p>}
        </details>
        {unit.theta === null ? <p>유효한 평가 기록이 아직 없습니다.</p> : <>
          {unit.next_review_at && <p>다음 복습: {new Date(unit.next_review_at).toLocaleString('ko-KR', { timeZone: 'Asia/Seoul' })} (한국 시간)</p>}
          {unit.high_confidence_error_count > 0 && <p>최근 확신했던 오답 {unit.high_confidence_error_count}개</p>}
        </>}
        {unit.reasons.length > 0 && <p className="help">현재 새 출제 조건을 충족하지 않습니다. 이전 학습 기록은 보존됩니다.</p>}
      </li>)}</ul>}
  </section>
}
function LearningSummaryPage({ enabled, onExpired }: Props) {
  const query = useApiQuery('/api/v1/learning/summary', parseLearningSummary, enabled, onExpired)
  const data = query.data
  return <>
    <h1 tabIndex={-1} id="learning-title">학습 현황</h1>
    <p className="intro">복습할 개념과 헷갈렸던 내용을 확인하세요. 같은 개념도 비교와 적용처럼 학습 목표에 따라 따로 집계합니다.</p>
    <ErrorNotice error={query.error} refresh={query.refresh} />
    {!data && !query.error && <p role="status">학습 현황을 확인하고 있습니다.</p>}
    {data && <>
      {data.pending && <p role="status">학습 상태 계산 중입니다. 아래에는 이전 결과가 표시됩니다.</p>}
      {data.recovery_required && <p role="status">복원 확인 대기 중입니다. 게시된 값을 최신 학습 상태로 신뢰할 수 없습니다.</p>}
      {!data.projection_available && <p role="status">게시된 계산 버전을 확인하지 못해 수치를 표시하지 않습니다.</p>}
      {data.counts && <>
        <dl className="metrics">
          <div><dt>복습할 내용</dt><dd>{data.counts.due}개</dd></div>
          <div><dt>확신했던 오답이 있는 내용</dt><dd>{data.counts.misconception}개</dd></div>
          <div><dt>평가를 마친 내용</dt><dd>{data.counts.studied}개</dd></div>
          <div><dt>새로 배울 내용</dt><dd>{data.counts.new}개</dd></div>
        </dl>
        <p className="help">복습 예정일이 지난 내용도 포함합니다. 실제 출제는 설정과 예산에 따라 달라질 수 있습니다.</p>
        <UnitList title="오늘 복습할 내용" units={data.due_units} limit={data.preview_limit} />
        <p className="help">답변할 때 확신도 3 또는 4를 선택했지만 틀린 내용을 모았습니다.</p>
        <UnitList title="맞다고 확신했지만 틀린 내용" units={data.misconception_units} limit={data.preview_limit} />
        <UnitList title="숙련도가 낮은 순서" units={data.weakest_units} limit={data.preview_limit} />
        <UnitList title="새로 출제할 수 있는 내용" units={data.new_units} limit={data.preview_limit} />
        {data.counts.blocked_studied > 0 && <p>이전에 공부한 내용 중 {data.counts.blocked_studied}개는 현재 새로 출제할 수 없습니다.</p>}
      </>}
      <details><summary>계산 기준과 버전</summary>
        <p>숙련도는 답변 점수와 문항 난도를 반영한 −3~3 사이의 값입니다. 확신도는 오답을 다시 살펴볼 때 사용합니다.</p>
        <p className="help">게시 버전 {data.published_source_version} · 입력 버전 {data.source_version}</p>
      </details>
    </>}
  </>
}

const guideTopics: Record<string, string> = {
  '/today': 'today', '/history': 'results', '/learning': 'results', '/knowledge/sync': 'sync',
  '/settings/llm': 'models', '/settings/usage': 'usage',
}

export default function QuizLearning(props: Props) {
  const { visit } = props
  const [path, params] = visit.path.split('?', 2)
  const review = /^\/knowledge\/issues(?:\/([0-9a-f-]{36}))?$/i.exec(path)
  const match = /^\/quiz\/([0-9a-f-]{36})(\/result)?$/i.exec(path)
  const topic = review ? 'review' : match ? (match[2] ? 'results' : 'today') : guideTopics[path]
  useEffect(() => {
    const heading = document.getElementById('learning-title')
    heading?.focus({ preventScroll: true })
    window.scrollTo(0, 0)
    document.title = (heading?.textContent ?? '내 학습 공간') + ' · Personal Learning App'
    return () => { document.title = 'Personal Learning App' }
  }, [visit.id])
  return <div className="learning-content">
    {topic && <a className="page-help" href={'/help?topic=' + topic} target="_blank" rel="noopener"
      aria-label="이 화면 도움말 (새 탭)">이 화면 도움말 ↗</a>}
    {path === '/help' ? <Help />
      : path === '/today' ? <TodayPage {...props} />
      : path === '/history' ? <HistoryPage {...props} search={params === undefined ? '' : `?${params}`} />
      : path === '/learning' ? <LearningSummaryPage {...props} />
      : path === '/knowledge/sync' ? <KnowledgeSync {...props} />
      : path === '/settings/usage' ? <LlmUsage {...props} />
      : path === '/settings/llm' ? <LlmSettings {...props} />
      : review ? <ReviewInbox {...props} issueId={review[1]} />
      : match ? <SessionPage {...props} sessionId={match[1]} results={Boolean(match[2])} />
      : <><h1 id="learning-title" tabIndex={-1}>화면을 찾지 못했습니다.</h1>
        <Link path="/today" navigate={props.navigate}>오늘 화면으로 이동</Link></>}
  </div>
}
