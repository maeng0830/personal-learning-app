import { useCallback, useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import QuizLearning from './QuizLearning'
import type { LearningVisit } from './QuizLearning'
import Navigation, { Brand } from './Navigation'
import Help from './Help'
import { createTodayEntry, errorCode, forbiddenMessage } from './quiz-api'

type Status = 'loading' | 'ready' | 'unavailable'
type SessionInfo =
  | { authenticated: false; admin_configured: boolean }
  | { authenticated: true; admin_configured: true; csrf_token: string; expires_at: string }

class AuthRequestError extends Error {
  status: number

  constructor(response: Response, code: string) {
    const messages: Record<number, string> = {
      401: '비밀번호를 확인하거나 다시 로그인해 주세요.',
      403: forbiddenMessage(code),
      422: '비밀번호 길이와 입력 형식을 확인해 주세요.',
      429: '로그인 시도가 많습니다. 잠시 후 다시 시도해 주세요.',
    }
    const seconds = Number(response.headers.get('Retry-After'))
    const message = response.status === 429 && Number.isInteger(seconds) && seconds > 0 && seconds <= 300
      ? `${seconds}초 후 다시 로그인해 주세요.`
      : messages[response.status] ?? '서버에 연결하지 못했습니다. 잠시 후 다시 확인해 주세요.'
    super(message)
    this.status = response.status
  }
}

async function authRequest(path: string, options: RequestInit = {}): Promise<Response> {
  const response = await fetch(`/api/v1/auth${path}`, {
    ...options, credentials: 'same-origin', cache: 'no-store',
    signal: options.signal ?? AbortSignal.timeout(10_000),
  })
  if (!response.ok) {
    const code = response.status === 403 ? errorCode(await response.json().catch(() => null)) : ''
    throw new AuthRequestError(response, code)
  }
  return response
}

function parseSession(value: unknown): SessionInfo {
  if (typeof value === 'object' && value !== null && 'authenticated' in value &&
      'admin_configured' in value && typeof value.admin_configured === 'boolean') {
    if (value.authenticated === false) {
      return { authenticated: false, admin_configured: value.admin_configured }
    }
    if (value.authenticated === true && value.admin_configured &&
        'csrf_token' in value && typeof value.csrf_token === 'string' &&
        'expires_at' in value && typeof value.expires_at === 'string' &&
        Number.isFinite(Date.parse(value.expires_at))) {
      return { authenticated: true, admin_configured: true,
        csrf_token: value.csrf_token, expires_at: value.expires_at }
    }
  }
  throw new Error('Invalid session response')
}

function learningPath() {
  const { pathname, search } = window.location
  return ['/', '/login'].includes(pathname) ? '/today' : pathname + search
}

export default function App() {
  const [status, setStatus] = useState<Status>('loading')
  const [session, setSession] = useState<SessionInfo | null>(null)
  const [attempt, setAttempt] = useState(0)
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const authRead = useRef<AbortController | null>(null)
  const [visit, setVisit] = useState<LearningVisit>(() => ({
    path: learningPath(),
    id: 0, today: createTodayEntry(),
  }))

  const navigate = useCallback((path: string) => {
    window.history.pushState(null, '', path)
    setVisit(previous => ({ path, id: previous.id + 1, today: createTodayEntry() }))
  }, [])
  const expired = useCallback(() => {
    authRead.current?.abort()
    setSession({ authenticated: false, admin_configured: true })
    setStatus('ready')
    setPassword('')
    setMessage('로그인 유효 기간이 끝났습니다. 다시 로그인해 주세요.')
  }, [])

  useEffect(() => {
    function popped() {
      const path = learningPath()
      setVisit(previous => ({ path, id: previous.id + 1, today: createTodayEntry() }))
    }
    window.addEventListener('popstate', popped)
    return () => window.removeEventListener('popstate', popped)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    authRead.current = controller
    const timeoutId = window.setTimeout(() => {
      setStatus('unavailable')
      controller.abort()
    }, 10_000)
    authRequest('/session', { signal: controller.signal })
      .then(async (response) => {
        const info = parseSession(await response.json())
        if (!controller.signal.aborted) {
          setSession(info)
          setStatus('ready')
        }
      })
      .catch(() => { if (!controller.signal.aborted) setStatus('unavailable') })
      .finally(() => window.clearTimeout(timeoutId))
    return () => {
      window.clearTimeout(timeoutId)
      controller.abort()
    }
  }, [attempt])

  useEffect(() => {
    if (!session?.authenticated) return
    const timeoutId = window.setTimeout(() => {
      authRead.current?.abort()
      setSession({ authenticated: false, admin_configured: true })
      setStatus('ready')
      setPassword('')
      setMessage('로그인 유효 기간이 끝났습니다. 다시 로그인해 주세요.')
    }, Math.max(0, Date.parse(session.expires_at) - Date.now()))
    return () => window.clearTimeout(timeoutId)
  }, [session])

  useEffect(() => {
    function recheck() {
      if (!busy && document.visibilityState === 'visible') {
        setMessage('')
        setAttempt((current) => current + 1)
      }
    }
    window.addEventListener('focus', recheck)
    document.addEventListener('visibilitychange', recheck)
    return () => {
      window.removeEventListener('focus', recheck)
      document.removeEventListener('visibilitychange', recheck)
    }
  }, [busy])

  function retry() {
    setStatus('loading')
    setMessage('')
    setAttempt((current) => current + 1)
  }

  function showError(error: unknown) {
    setMessage(error instanceof AuthRequestError ? error.message : '연결을 확인한 뒤 다시 시도해 주세요.')
    if (error instanceof AuthRequestError && error.status === 401) {
      setSession({ authenticated: false, admin_configured: true })
    } else if (!(error instanceof AuthRequestError) || error.status >= 500) {
      setStatus('unavailable')
    }
  }

  async function signIn(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const length = Array.from(password).length
    if (length < 11 || length > 128) {
      setMessage('비밀번호는 11~128자로 입력해 주세요.')
      return
    }
    setBusy(true)
    setMessage('')
    const input = password
    setPassword('')
    try {
      const response = await authRequest('/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: input }),
      })
      authRead.current?.abort()
      setSession(parseSession(await response.json()))
      setStatus('ready')
      setVisit(previous => ({ ...previous, id: previous.id + 1, today: createTodayEntry() }))
    } catch (error) { showError(error) }
    finally { setBusy(false) }
  }

  async function signOut() {
    if (busy || !session?.authenticated) return
    setBusy(true)
    setMessage('')
    try {
      await authRequest('/logout', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': session.csrf_token },
        body: '{}',
      })
      authRead.current?.abort()
      setSession({ authenticated: false, admin_configured: true })
      setPassword('')
    } catch (error) { showError(error) }
    finally { setBusy(false) }
  }

  const ready = status === 'ready' && session?.authenticated
  const page = visit.path.split('?')[0]
  return <>
    {ready && <Navigation key={visit.id} path={visit.path} navigate={navigate} expiresAt={session.expires_at}
      busy={busy} signOut={signOut} />}
    {page === '/help' && !session?.authenticated ? <main className="public-guide learning-content">
      <Brand />
      <Help />
      {message && <p className="error" role="alert">{message}</p>}
      <p><a href="/login">로그인 화면으로 이동</a> · 로그인하면 오늘의 학습이 열리며 출제 비용이 발생할 수 있습니다.</p>
    </main> : !ready && <main className="login">
      <Brand />
      {!session?.authenticated && <><h1>배운 것을,<br />오래 기억하도록.</h1>
        <p className="intro">공부한 지식을 회상하고 차근차근 복습하는 나만의 학습 공간입니다.</p></>}
      <section aria-labelledby="auth-heading" aria-busy={busy || status === 'loading'}>
        <h2 id="auth-heading">{session?.authenticated ? '연결 확인' : '관리자 로그인'}</h2>
        {status === 'loading' && <p role="status">로그인 상태를 확인하고 있습니다.</p>}
        {status === 'unavailable' && <>
          <p role="status">서버에 연결할 수 없습니다. 잠시 후 다시 확인해 주세요.</p>
          <button onClick={retry} disabled={busy}>다시 확인</button>
        </>}
        {status === 'ready' && session && !session.admin_configured && <>
          <p>관리자 비밀번호를 먼저 설정해 주세요.</p>
          <p>앱을 실행한 터미널에서 아래 명령을 실행한 뒤 다시 확인해 주세요.</p>
          <code className="setup-command">docker compose exec app python -m personal_learning_app.admin init</code>
          <button onClick={retry}>다시 확인</button>
        </>}
        {status === 'ready' && session?.admin_configured && !session.authenticated &&
          <form onSubmit={signIn}>
            <label htmlFor="password">관리자 비밀번호</label>
            <input id="password" name="password" type="password" autoComplete="current-password"
              required disabled={busy} value={password} onChange={(event) => setPassword(event.target.value)}
              aria-describedby="password-help" />
            <p id="password-help" className="help">11~128자이며 공백과 한글을 그대로 사용합니다.</p>
            {page === '/today' && <p className="cost-note">로그인하면 오늘의 학습이 열립니다. 새 문제를 준비할 때 AI 사용 비용이 발생할 수 있어요.</p>}
            <button type="submit" disabled={busy}>{busy ? '로그인 중…' : '로그인'}</button>
          </form>}
        {message && <p className="error" role="alert">{message}</p>}
      </section>
      {!session?.authenticated && <p><a href="/help">사용 가이드</a></p>}
    </main>}
    {session?.authenticated && <main className="learning-shell" hidden={!ready}>
      {message && <p className="error-notice" role="alert">{message}</p>}
      <QuizLearning key={`${visit.id}:${session.csrf_token}`} visit={visit} csrf={session.csrf_token} enabled={status === 'ready' && !busy}
        navigate={navigate} onExpired={expired} />
    </main>}
  </>
}
