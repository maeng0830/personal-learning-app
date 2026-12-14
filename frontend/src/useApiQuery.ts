import { useCallback, useEffect, useState } from 'react'
import { QuizRequestError, apiRequest } from './quiz-api'

export function useApiQuery<T>(path: string, parse: (value: unknown) => T, enabled: boolean,
  onExpired: () => void, onData?: (value: T) => void, poll = true) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<Error | null>(null)
  const [attempt, setAttempt] = useState(0)
  const refresh = useCallback(() => setAttempt(value => value + 1), [])
  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    let timer = 0
    let pending = false
    async function load() {
      if (pending || controller.signal.aborted || document.visibilityState !== 'visible') return
      window.clearTimeout(timer)
      pending = true
      try {
        const value = parse(await apiRequest(path, { signal: controller.signal }))
        if (!controller.signal.aborted) { onData?.(value); setData(value); setError(null) }
      } catch (reason) {
        if (!controller.signal.aborted) {
          setError(reason instanceof Error ? reason : new Error('연결을 다시 확인해 주세요.'))
          if (reason instanceof QuizRequestError && reason.status === 401) onExpired()
        }
      } finally {
        pending = false
        if (poll && !controller.signal.aborted) timer = window.setTimeout(() => { void load() }, 3000)
      }
    }
    function visible() { if (document.visibilityState === 'visible') void load() }
    void load()
    window.addEventListener('focus', visible)
    document.addEventListener('visibilitychange', visible)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
      window.removeEventListener('focus', visible)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [path, parse, enabled, onExpired, onData, attempt, poll])
  return { data, error, refresh }
}
