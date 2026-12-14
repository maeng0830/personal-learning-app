import { useRef, useSyncExternalStore } from 'react'
import type { MouseEvent, ReactNode } from 'react'

type Navigate = (path: string) => void

export function Link({ path, navigate, children, current }: {
  path: string; navigate: Navigate; children: ReactNode; current?: 'page' | 'location'
}) {
  function open(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
    event.preventDefault()
    navigate(path)
  }
  return <a href={path} aria-current={current} onClick={open}>{children}</a>
}

const icons = {
  home: 'M3 10l9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z',
  history: 'M3 11a9 9 0 1 1 2 7M3 5v6h5m4-4v5l4 2',
  progress: 'M4 20V12m8 8V4m8 16V9',
  sync: 'M4 11a8 8 0 0 1 14-4l2 2M20 4v5h-5M20 13a8 8 0 0 1-14 4l-2-2M4 20v-5h5',
  inbox: 'M3 13l3-9h12l3 9v7H3ZM3 13h5l2 3h4l2-3h5',
  usage: 'M12 2v20m5-15H9a4 4 0 0 0 0 8h6a3 3 0 0 1 0 6H6',
  settings: 'M10 2h4l1 3 2 1 3-.3 2 3.4-2 2.2v2l2 2.2-2 3.4-3-.4-2 1-1 2.5h-4l-1-2.5-2-1-3 .4-2-3.4 2-2.2v-2L2 9l2-3.4 3 .3 2-1Z M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0',
  help: 'M22 12A10 10 0 1 1 2 12a10 10 0 1 1 20 0ZM9 9a3 3 0 1 1 5 2.3c-1 .8-2 1-2 2.7m0 3v.1',
  account: 'M16 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21a8 7 0 0 1 16 0',
  menu: 'M3 6h18M3 12h18M3 18h18',
  close: 'M5 5l14 14M5 19 19 5',
}

function Icon({ name }: { name: keyof typeof icons }) {
  return <svg aria-hidden="true" width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth={name === 'progress' ? 3 : 1.8} strokeLinecap="round" strokeLinejoin="round">
    <path d={icons[name]} />
  </svg>
}

export function Brand() {
  return <div className="brand">
    <svg viewBox="0 0 40 40" width="37" height="37" aria-hidden="true">
      <path fill="#12634e" d="M2 10Q13 9 19 15v22Q10 31 2 32Zm36 0Q27 9 21 15v22q9-6 17-5Z" />
      <path fill="#69a97c" d="M20 12Q9 13 9 2q9 0 11 10Z" />
      <path fill="#d99a31" d="M21 12Q21 4 31 2q0 9-10 10Z" />
    </svg>내 학습 공간
  </div>
}

const compact = window.matchMedia('(max-width: 880px)')
function subscribe(listener: () => void) {
  compact.addEventListener('change', listener)
  return () => compact.removeEventListener('change', listener)
}

export default function Navigation({ path, navigate, expiresAt, busy, signOut }: {
  path: string; navigate: Navigate; expiresAt: string; busy: boolean; signOut: () => void
}) {
  const mobile = useSyncExternalStore(subscribe, () => compact.matches)
  const drawer = useRef<HTMLDialogElement>(null)
  const page = path.split('?')[0]
  function item(url: string, icon: keyof typeof icons, label: string) {
    const nested = page.startsWith(url + '/') || (url === '/today' && page.startsWith('/quiz/'))
    return <Link path={url} navigate={navigate} current={page === url ? 'page' : nested ? 'location' : undefined}>
      <Icon name={icon} />{label}
    </Link>
  }
  const content = <>
    <div className="nav-heading">
      <Brand />
      {mobile && <button aria-label="메뉴 닫기" onClick={() => drawer.current?.close()}><Icon name="close" /></button>}
    </div>
    <nav aria-label="학습 메뉴">
      {item('/today', 'home', '오늘의 학습')}
      {item('/history', 'history', '학습 이력')}
      {item('/learning', 'progress', '학습 현황')}
      <p>지식 관리</p>
      {item('/knowledge/sync', 'sync', '자료 동기화')}
      {item('/knowledge/issues', 'inbox', '검토함')}
      <div className="nav-tools">
        {item('/help', 'help', '사용 가이드')}
        {item('/settings/llm', 'settings', 'LLM 설정')}
        {item('/settings/usage', 'usage', '사용량 및 비용')}
      </div>
    </nav>
    <details className="account">
      <summary><Icon name="account" />내 계정</summary>
      <p>로그인 만료 시각<br /><time dateTime={expiresAt}>{new Date(expiresAt).toLocaleString('ko-KR')}</time></p>
      <button className="secondary" disabled={busy} onClick={() => { drawer.current?.close(); signOut() }}>
        {busy ? '로그아웃 중…' : '로그아웃'}
      </button>
    </details>
  </>
  if (!mobile) return <aside className="sidebar">{content}</aside>
  return <>
    <header className="mobile-bar">
      <button aria-label="메뉴 열기" aria-haspopup="dialog" onClick={() => drawer.current?.showModal()}>
        <Icon name="menu" />
      </button>
      <Brand />
    </header>
    <dialog ref={drawer} aria-label="학습 메뉴" className="nav-drawer"
      onClick={event => { if (event.target === event.currentTarget) drawer.current?.close() }}>
      <div className="sidebar">{content}</div>
    </dialog>
  </>
}
