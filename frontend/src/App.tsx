import { useEffect, useState } from 'react'

type Status = 'loading' | 'ready' | 'unavailable'

export default function App() {
  const [status, setStatus] = useState<Status>('loading')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    const timeoutId = window.setTimeout(() => {
      setStatus('unavailable')
      controller.abort()
    }, 10_000)
    fetch('/health/ready', { signal: controller.signal, cache: 'no-store' })
      .then(async (response) => {
        const body: unknown = await response.json()
        const ready = response.ok && typeof body === 'object' && body !== null &&
          'status' in body && body.status === 'ok'
        if (!controller.signal.aborted) setStatus(ready ? 'ready' : 'unavailable')
      })
      .catch(() => {
        if (!controller.signal.aborted) setStatus('unavailable')
      })
      .finally(() => window.clearTimeout(timeoutId))
    return () => {
      window.clearTimeout(timeoutId)
      controller.abort()
    }
  }, [attempt])

  function retry() {
    setStatus('loading')
    setAttempt((current) => current + 1)
  }

  const messages = {
    loading: '연결을 확인하고 있습니다.',
    ready: '앱에 정상적으로 연결되었습니다.',
    unavailable: '아직 연결할 수 없습니다. 잠시 후 다시 확인해 주세요.',
  }

  return (
    <main>
      <p className="eyebrow">PERSONAL LEARNING APP</p>
      <h1>배운 것을,<br />오래 기억하도록.</h1>
      <p className="intro">공부한 지식을 회상하고 차근차근 복습하는 나만의 학습 공간입니다.</p>
      <section aria-labelledby="connection-heading">
        <div className="status-heading">
          <span className={`dot ${status}`} aria-hidden="true" />
          <h2 id="connection-heading">연결 상태</h2>
        </div>
        <p role="status" aria-live="polite">{messages[status]}</p>
        {status === 'unavailable' && <button onClick={retry}>다시 확인</button>}
      </section>
      <p className="note">학습 기능을 준비하고 있습니다. 현재는 앱의 연결 상태를 확인할 수 있습니다.</p>
    </main>
  )
}
