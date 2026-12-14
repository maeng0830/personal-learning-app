import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { createTodayEntry, QuizRequestError } from '../src/quiz-api.ts'

const originalFetch = globalThis.fetch
const visibility = { visibilityState: 'visible' }
Object.defineProperty(globalThis, 'document', {
  value: visibility, configurable: true,
})
afterEach(() => {
  globalThis.fetch = originalFetch
  visibility.visibilityState = 'visible'
})
after(() => { Reflect.deleteProperty(globalThis, 'document') })
const today = {
  session_date: '2026-12-08', session: null, job: null,
  generation_action: 'START', reason: null,
  learning_state: { pending: false, recovery_required: false },
}
function response(value) { return new Response(JSON.stringify(value), { status: 200 }) }

test('StrictMode cleanup and remount share one entry request and one POST', async () => {
  const calls = []
  let resolveGet
  globalThis.fetch = (path, options) => {
    calls.push([path, options.method ?? 'GET'])
    return options.method === 'POST' ? Promise.resolve(response({ ...today, generation_action: 'NONE' }))
      : new Promise(resolve => { resolveGet = resolve })
  }
  const entry = createTodayEntry()
  const first = entry.open('test-csrf')
  entry.close()
  const remount = entry.open('test-csrf')
  assert.equal(first, remount)
  resolveGet(response(today))
  await remount
  entry.close()
  await entry.open('test-csrf')
  assert.deepEqual(calls, [['/api/v1/quiz/today', 'GET'], ['/api/v1/quiz/today/generate', 'POST']])
})

test('leaving before GET completes prevents a late generation POST', async () => {
  let resolveGet
  const calls = []
  globalThis.fetch = (path) => {
    calls.push(path)
    return new Promise(resolve => { resolveGet = resolve })
  }
  const entry = createTodayEntry()
  const request = entry.open('test-csrf')
  entry.close()
  resolveGet(response(today))
  await request
  assert.deepEqual(calls, ['/api/v1/quiz/today'])
})

test('ambiguous POST failure is not repeated by reopening the same entry', async () => {
  const calls = []
  globalThis.fetch = async (path, options) => {
    calls.push(path)
    if (options.method === 'POST') throw new TypeError('connection lost')
    return response(today)
  }
  const entry = createTodayEntry()
  await assert.rejects(entry.open('test-csrf'), /저장 상태/)
  entry.close()
  await assert.rejects(entry.open('test-csrf'), /저장 상태/)
  assert.equal(calls.filter(p => p.endsWith('/generate')).length, 1)
})

test('an initially hidden entry stays read only after a focus or auth recheck', async () => {
  const calls = []
  globalThis.fetch = async (path) => { calls.push(path); return response(today) }
  visibility.visibilityState = 'hidden'
  const entry = createTodayEntry()
  await entry.open('test-csrf')
  entry.close()
  visibility.visibilityState = 'visible'
  await entry.open('test-csrf')
  assert.deepEqual(calls, ['/api/v1/quiz/today'])
})

test('becoming visible before the initial GET completes cannot start generation', async () => {
  let resolveGet
  const calls = []
  globalThis.fetch = (path, options) => {
    calls.push(path)
    if (options.method === 'POST') return Promise.resolve(response({ ...today, generation_action: 'NONE' }))
    return new Promise(resolve => { resolveGet = resolve })
  }
  visibility.visibilityState = 'hidden'
  const request = createTodayEntry().open('test-csrf')
  visibility.visibilityState = 'visible'
  resolveGet(response(today))
  await request
  assert.deepEqual(calls, ['/api/v1/quiz/today'])
})

test('auth recovery cannot revive a cancelled entry while its GET is pending', async () => {
  let resolveGet
  const calls = []
  globalThis.fetch = (path, options) => {
    calls.push(path)
    if (options.method === 'POST') return Promise.resolve(response({ ...today, generation_action: 'NONE' }))
    return new Promise(resolve => { resolveGet = resolve })
  }
  const entry = createTodayEntry()
  const first = entry.open('test-csrf')
  entry.close()
  await Promise.resolve()
  const recovered = entry.open('test-csrf')
  resolveGet(response(today))
  await Promise.all([first, recovered])
  assert.deepEqual(calls, ['/api/v1/quiz/today'])
})

test('unauthorized and malformed GET responses never trigger POST', async t => {
  for (const invalid of [false, true]) {
    await t.test(invalid ? 'malformed' : 'unauthorized', async () => {
      const calls = []
      globalThis.fetch = async (path) => {
        calls.push(path)
        return invalid ? response({ ...today, generation_action: 'unknown' })
          : new Response(JSON.stringify({ error: { code: 'AUTH_REQUIRED' } }), { status: 401 })
      }
      const request = createTodayEntry().open('test-csrf')
      await assert.rejects(request, invalid ? Error : QuizRequestError)
      assert.deepEqual(calls, ['/api/v1/quiz/today'])
    })
  }
})

test('403은 확인한 오류 코드에 따라 접속 주소와 로그인 상태를 구분한다', () => {
  assert.match(new QuizRequestError(403, 'ORIGIN_REJECTED').message, /주소와 포트 번호/)
  assert.match(new QuizRequestError(403, 'CSRF_REJECTED').message, /로그인 상태/)
  assert.match(new QuizRequestError(403, 'OTHER').message, /접근 권한/)
})
