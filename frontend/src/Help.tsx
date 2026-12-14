import { useEffect } from 'react'

const topics = {
  start: '처음 설정하기',
  sync: '노트를 학습 자료로 가져오기',
  models: '출제와 채점에 쓸 모델 설정하기',
  today: '매일 학습하기',
  results: '채점 결과와 복습일 읽기',
  review: '잘못된 내용 고치기',
  usage: '사용량과 비용 확인하기',
  trouble: '문제 해결하기',
}

type Topic = keyof typeof topics
function showTopic(topic: Topic) {
  const heading = document.getElementById('guide-' + topic)
  heading?.focus({ preventScroll: true })
  heading?.scrollIntoView()
}

export default function Help() {
  useEffect(() => {
    const topic = new URLSearchParams(window.location.search).get('topic')
    if (!topic || !Object.hasOwn(topics, topic)) return
    const frame = requestAnimationFrame(() => showTopic(topic as Topic))
    return () => cancelAnimationFrame(frame)
  }, [])

  return <div className="guide">
    <h1 id="learning-title" tabIndex={-1}>사용 가이드</h1>
    <p className="intro">처음에는 자료와 모델을 준비합니다. 그다음부터는 오늘의 학습에서 바로 복습할 수 있어요.</p>
    <div className="guide-topics">
      {Object.entries(topics).map(([id, label], index) =>
        <button key={id} onClick={() => showTopic(id as Topic)}><span>{index + 1}</span>{label}</button>)}
    </div>
    <section>
      <h2 id="guide-start" tabIndex={-1}>{topics.start}</h2>
      <p>설치할 때 정한 주소로 접속하세요. 바로 출제하지 않고 준비 상태를 확인하려면{' '}
        <a href="/knowledge/sync">자료 동기화</a>에서 로그인하세요.</p>
      <details><summary>처음이라 관리자 비밀번호가 없어요</summary>
        <p>앱이 실행 중일 때 WSL 터미널에서 학습 앱 프로젝트 폴더로 이동해 아래 명령을 실행하세요.</p>
        <code className="setup-command">docker compose exec app python -m personal_learning_app.admin init</code>
        <p>11~128자 비밀번호를 두 번 입력합니다. 입력하는 글자는 보이지 않습니다.
          등록한 뒤 로그인 화면에서 <b>다시 확인</b>을 누르면 비밀번호 입력란이 나타납니다.</p>
      </details>
      <p>이미 설정했다면 자료 동기화에서 최근 반영 날짜를, LLM 설정에서 두 모델과 남은 예산을 확인하세요.</p>
    </section>
    <section>
      <h2 id="guide-sync" tabIndex={-1}>{topics.sync}</h2>
      <ol>
        <li>Obsidian에서 학습용 보관함의 notes 폴더에 노트를 작성합니다.
          <blockquote>예시 노트 · 컨테이너 데이터<br />컨테이너를 삭제해도 볼륨에 저장한 파일은 남는다.</blockquote></li>
        <li>Vault 프로젝트에서 에이전트에게 <code>ingest-wiki</code> 스킬로 노트를 수집하고 검증해 달라고 요청하세요.
          발행 결과에 표시된 학습 자료 ID를 확인하세요. 변경이 없으면 기존 발행본을 사용합니다.</li>
        <li><a href="/knowledge/sync">자료 동기화 열기</a>에서 해당 범위의 <b>최신 발행본 찾기</b>를 누릅니다.
          학습 자료 옆 ID를 선택하거나 직접 입력한 뒤 <b>학습 자료 가져오기</b>를 누르세요.
          여러 건이면 최신 후보 한 건만 보이므로 나머지는 실제 발행본 ID를 입력하세요. 잘못된 ID로 학습 자료를 가져오면 새 출제가 차단될 수 있습니다.</li>
        <li><b>반영 완료</b>와 최근 반영 ID를 확인합니다. <b>최근 반영 내역 보기</b>로 추가·수정·제외 건수를 볼 수 있어요.
          검증이 끝나고 학습 범위에 포함된 내용만 출제합니다.</li>
      </ol>
      <details><summary>등록한 범위가 없어요</summary>
        <p>처음 한 번 <b>새 범위 등록 · 고급</b>에서 Vault의 범위 키, 보관함 ID, 범위 ID와 서버 발행 폴더 아래의 상대 경로를 입력하고
          <b> 범위 설정 저장</b>을 누르세요. 보관함 원본 경로는 입력하지 않습니다.</p>
      </details>
    </section>
    <section>
      <h2 id="guide-models" tabIndex={-1}>{topics.models}</h2>
      <ol>
        <li><a href="/settings/llm">LLM 설정 열기</a>에서 서버 키와 외부 전송 허용 상태를 확인합니다.
          키는 서버에만 등록합니다. 서버 설정이 필요하면 학습 앱 프로젝트의 <code>docs/operations.md</code>에서 ‘출제와 채점의 LLM 설정’을 확인하세요.</li>
        <li>필요하면 <b>모델 목록 업데이트</b>를 누르세요. 서버에서 OpenAI에 목록을 요청합니다.
          목록에 있어도 앱이 출제 형식과 단가를 확인한 모델만 선택할 수 있어요.</li>
        <li>퀴즈 출제와 주관식 채점에서 각각 모델, 최대 출력 토큰, 제한 시간을 입력하고 설정을 저장하세요.
          예를 들어 출제는 최대 8,192토큰과 120초, 채점은 최대 2,048토큰과 60초로 시작할 수 있습니다.
          두 항목이 <b>설정 완료</b>인지 확인합니다. 저장만으로는 출제하지 않습니다.</li>
      </ol>
    </section>
    <section>
      <h2 id="guide-today" tabIndex={-1}>{topics.today}</h2>
      <p className="cost-note"><strong>오늘의 학습을 열면</strong> 새 문제 준비가 자동으로 시작되거나 재개될 수 있습니다.
        출제와 주관식 채점에는 비용이 발생할 수 있어요. 검증 자료와 채점에 필요한 답변은 입력 토큰 계산과 모델 호출 때 각각 전송됩니다.</p>
      <ol>
        <li><a href="/today">오늘의 학습 열기</a>에서 문제가 준비되면 <b>문제 풀기</b>를 누르세요.
          같은 날 다시 열면 기존 문제와 제출 기록이 남습니다.</li>
        <li>선택지를 고르거나 답변을 적고, 얼마나 확신하는지 1~4 중 하나를 선택합니다.
          예를 들어 답이 거의 맞는다고 생각하면 <b>3 · 대체로 확신</b>을 선택하세요.</li>
        <li><b>답변 제출</b> 후에는 내용을 바꿀 수 없습니다. 풀이 화면에서 <b>결과 모아 보기</b>를 누르세요. 오늘의 학습에서도 <b>결과 보기</b>로 확인할 수 있습니다.</li>
      </ol>
    </section>
    <section>
      <h2 id="guide-results" tabIndex={-1}>{topics.results}</h2>
      <p><a href="/history">학습 이력 열기</a>에서 날짜별 결과를 확인합니다. 부분 정답은 기준의 일부를 충족한 답변입니다.
        채점 대기 중이면 나중에 다시 확인하세요. 최종 미채점은 답변을 보존하고 점수와 숙련도 계산에서 제외합니다.</p>
      <p><a href="/learning">학습 현황 열기</a>에서 오늘 복습할 내용과 다음 복습일을 확인하세요.
        숙련도는 점수와 문항 난도를 반영한 −3~3 사이의 값이며, 높을수록 익숙한 내용입니다.
        복습일이 지나도 출제 조건과 예산에 따라 오늘 문제에 포함되지 않을 수 있습니다.</p>
      <p>확신도는 점수를 바꾸지 않습니다. 3이나 4를 골랐다가 틀렸다면 <b>맞다고 확신했지만 틀린 내용</b>에서 찾아 다시 읽어 보세요.</p>
    </section>
    <section>
      <h2 id="guide-review" tabIndex={-1}>{topics.review}</h2>
      <ol>
        <li>최신 학습 자료를 반영한 뒤 자료 동기화에서 <b>수정 제안</b>을 가져오세요.</li>
        <li><a href="/knowledge/issues">검토함 열기</a>에서 근거와 교체 전후 문구를 비교합니다.
          동의하면 <b>수정 승인</b>을 누르세요. 아직 판단하기 어렵다면 보류할 수 있습니다.</li>
        <li>승인은 요청만 저장합니다. Vault 프로젝트에서 승인 요청을 받아 노트를 정정하는 작업을 직접 시작하세요.
          처리가 끝나면 자료 동기화에서 정정 결과와 수정 후 발행된 학습 자료를 모두 가져옵니다.</li>
        <li>검토함에서 정정 완료를 확인한 뒤 최신 내용과 근거를 읽고 원하는 항목별로 <b>학습 범위에 추가</b>를 누르세요.
          승인하지 않은 내용은 계속 제외됩니다. 내용이 다시 바뀌면 새로 확인해야 합니다.</li>
      </ol>
    </section>
    <section>
      <h2 id="guide-usage" tabIndex={-1}>{topics.usage}</h2>
      <p><a href="/settings/usage">사용량 및 비용 열기</a>에서 서울 기준 월을 선택합니다. 출제와 채점이 월 10달러 한도를 함께 씁니다.
        여러 문제를 한 번에 출제한 요청은 한 건이고 재시도는 각각 한 건입니다.</p>
      <p>호출을 펼쳐 사전 계산과 실제 입력·출력 토큰을 비교하세요. 비용 확인 중에는 예약액만큼 남은 예산이 줄어듭니다.
        예를 들어 0.06달러를 예약하고 0.02달러로 정산하면 예산에 반영되는 금액은 0.02달러입니다.</p>
      <p>수동 대조한 금액을 우선 반영하고, 복원 후 월 조정액은 월 합계에만 포함합니다. 입력 계산에 별도 요금이 있는지와 크레딧 적용 후 결제액은 OpenAI에서 확인하세요.</p>
    </section>
    <section>
      <h2 id="guide-trouble" tabIndex={-1}>{topics.trouble}</h2>
      <details><summary>접속 주소를 확인하라고 나와요</summary>
        <p>설치할 때 지정한 주소와 포트 번호를 확인하세요. localhost와 127.0.0.1도 서로 다른 주소로 처리됩니다.</p></details>
      <details><summary>발행본을 찾지 못하거나 새 출제가 중단됐어요</summary>
        <p>Vault에서 발행이 끝났는지, 범위와 파일 종류가 맞는지 확인합니다. 최근 반영 ID와 실패 사유를 먼저 확인하세요.
          새 버전이 필요하면 Vault에서 다시 발행한 뒤 더 높은 버전의 학습 자료를 가져오세요.</p></details>
      <details><summary>OpenAI 요청이 거절됐어요</summary>
        <p>목록 갱신에 실패하면 기존 목록과 설정은 유지됩니다. 키와 프로젝트의 모델 목록 읽기 권한을 확인하세요.
          출제나 채점이 실패했다면 서버 전송 설정, 모델 접근 권한, 한도와 크레딧을 확인합니다. HTTP 상태만으로 과금 여부를 판단할 수 없습니다.</p></details>
      <details><summary>오늘 문제가 나오지 않아요</summary>
        <p>준비 중에는 진행 상황이 자동으로 갱신됩니다. 학습 자료, 모델 설정과 예산을 확인하세요.
          출제가 종료됐거나 일부만 공개된 날에는 추가 출제 없이 다음 날 0시(한국 시간)부터 다시 시작할 수 있습니다.</p></details>
      <details><summary>제출 후 연결이 끊겼어요</summary>
        <p>입력 화면을 닫지 말고 연결이 돌아오면 <b>저장 상태 확인</b>을 먼저 누르세요.
          여전히 저장이 확인되지 않으면 <b>같은 답변 다시 보내기</b>를 누르세요.</p></details>
    </section>
  </div>
}
