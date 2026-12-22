import type { ReactNode } from "react"
import { fmtSpan } from "@/lib/console"
import type { Span } from "@/lib/account"

/** Where the time went, as one bar: each part is as wide as it was long. */
export function TimeBar({ spans }: { spans: Span[] }) {
  if (spans.length === 0) return null
  return (
    <>
      <div className="sx-span" aria-hidden>
        {spans.map((s, i) => (
          <i key={i} className={s.who} style={{ flexGrow: s.ms, flexBasis: 0 }} />
        ))}
      </div>
      <ul className="sx-spankey">
        {spans.map((s, i) => (
          <li key={i} className={s.who}>
            <span><b>{fmtSpan(s.ms)}</b> {s.label.charAt(0).toLowerCase() + s.label.slice(1)}</span>
          </li>
        ))}
      </ul>
    </>
  )
}

export interface Answer { q: string; a: ReactNode; note?: ReactNode }

export function Account({ sentence, context, spans, answers }: { sentence: ReactNode; context?: ReactNode; spans: Span[]; answers?: Answer[] }) {
  return (
    <section className="sx-account" aria-label="What happened">
      <p className="say">{sentence}</p>
      {context && <div className="ctx">{context}</div>}
      <TimeBar spans={spans} />
      {answers && answers.length > 0 && (
        <dl className="sx-answers">
          {answers.map((x) => (
            <div key={x.q}>
              <dt>{x.q}</dt>
              <dd>
                {x.a}
                {x.note && <small>{x.note}</small>}
              </dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  )
}
