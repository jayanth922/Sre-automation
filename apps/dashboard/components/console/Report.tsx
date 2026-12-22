import { InlineMarkdown, Markdown } from "@/components/console/Markdown"
import { type ReportPart, reportParts } from "@/lib/plain"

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

function Part({ part }: { part: ReportPart }) {
  return (
    <section>
      <h3>{part.heading}</h3>
      {part.points.length > 0 ? <Points points={part.points} /> : <Markdown text={part.body} />}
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
