import { InlineMarkdown, Markdown } from "@/components/console/Markdown"
import { type ReportPart, reportParts, stepsOf } from "@/lib/plain"

const SHOWN = 3

/** One point to a line, the first few shown and the rest a click away. */
export function Points({ points }: { points: string[] }) {
  const list = (xs: string[]) => <ul>{xs.map((p, i) => <li key={i}><InlineMarkdown text={p} /></li>)}</ul>
  const more = points.length - SHOWN
  // One left over is not worth a click.
  if (more <= 1) return <div className="sx-doc">{list(points)}</div>
  return (
    <div className="sx-doc">
      {list(points.slice(0, SHOWN))}
      <details>
        <summary className="sx-tracesum">{more} more details</summary>
        {list(points.slice(SHOWN))}
      </details>
    </div>
  )
}

/** What to do, in order, with the explanation in a quieter line below. */
function Steps({ body }: { body: string }) {
  const read = stepsOf(body)
  if (!read) return <Markdown text={body} />
  return (
    <div className="sx-doc sx-steps">
      <ol>
        {read.steps.map((s, i) => (
          <li key={i}>
            <InlineMarkdown text={s.lead} />
            {s.detail.map((d, j) => <div key={j} className="why"><InlineMarkdown text={d} /></div>)}
          </li>
        ))}
      </ol>
      {read.after && <Markdown text={read.after} />}
    </div>
  )
}

function Part({ part }: { part: ReportPart }) {
  return (
    <section>
      <h3>{part.heading}</h3>
      {part.points.length > 0 ? <Points points={part.points} /> : <Steps body={part.body} />}
    </section>
  )
}

/** The agent's report, in its own words, one point to a line. The short version
 *  is shown at the top of the page, so it is not repeated here. */
export function Report({ text }: { text: string }) {
  const report = reportParts(text)
  if (!report) return <div style={{ marginTop: 12 }}><Markdown text={text} /></div>
  return <div className="sx-report">{report.parts.map((p) => <Part key={p.heading} part={p} />)}</div>
}
