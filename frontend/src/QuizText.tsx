// 모델이 작성한 텍스트에서 코드 표기만 구분합니다. HTML과 링크는 해석하지 않습니다.
export function InlineCode({ text }: { text: string }) {
  return text.split(/(?<!`)`([^`\r\n]+)`(?!`)/).map((part, i) =>
    i % 2 ? <code key={i}>{part}</code> : part)
}

export default function QuizText({ text }: { text: string }) {
  const parts = text.replace(/\r\n/g, '\n').split(/^```[\w.+-]*[ \t]*\n([\s\S]*?)\n```[ \t]*$/m)
  return <div className="quiz-text">{parts.map((part, i) => {
    if (i % 2) return <pre key={i}><code>{part}</code></pre>
    const prose = part.replace(/^\n|\n$/g, '')
    return prose && <p className="preserve-lines" key={i}><InlineCode text={prose} /></p>
  })}</div>
}
