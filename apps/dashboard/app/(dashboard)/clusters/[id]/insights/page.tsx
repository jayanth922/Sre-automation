"use client"

import { useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { ConsolePage } from "@/components/console/ConsolePage"
import { Bar, Chart } from "@/components/console/Chart"
import { ErrorNote } from "@/components/console/ui"
import { answerSentence, measureText, readings, valueText } from "@/lib/ask"
import { LEVELS, apiErrorDetail, type NLQueryResult } from "@/lib/console"

// None names a service, so each works on any cluster.
const EXAMPLES = [
  "which service is slowest over the last hour",
  "error rate for each service over the last 30 minutes",
  "how many requests failed today",
  "traffic for the whole cluster over the last 6 hours",
]

/** How the chart reads each measure; the level is where the dashboard says "Degraded". */
function chartOf(a: NLQueryResult) {
  switch (a.kind) {
    case "error_rate":
    case "error_count":
      return { label: "Requests that failed", unit: "%", dp: 2, floor: LEVELS.errors.warn, limit: { at: LEVELS.errors.warn, label: "Degraded from 1%" } }
    case "latency":
      return a.quantile === 0.95
        ? { label: "p95 response time", unit: " ms", dp: 0, floor: LEVELS.latency.warn, limit: { at: LEVELS.latency.warn, label: "Degraded from 500 ms" } }
        : { label: `p${Math.round((a.quantile ?? 0.95) * 100)} response time`, unit: " ms", dp: 0 }
    case "cpu":
      return { label: "CPU in use", unit: "%", dp: 1 }
    case "memory":
      return { label: "Memory, as the saved query gives it", dp: 2 }
    default:
      return { label: "Requests per second", dp: 1 }
  }
}

function Answer({ a, clusterId }: { a: NLQueryResult; clusterId: string }) {
  const rows = readings(a)
  const max = rows[0]?.value ?? 0
  return (
    <>
      <p style={{ margin: "6px 0 0", fontSize: 20, fontWeight: 600, lineHeight: 1.4, textWrap: "balance" }}>
        {answerSentence(a) ?? "Prometheus has no readings for this. The service may have had no requests, so try a longer period."}
      </p>
      {a.note && <p className="sx-help">{a.note}</p>}
      {a.by_service && rows.length > 1 && (
        <table className="sx-tbl" style={{ marginTop: 16 }}>
          <thead>
            <tr>
              <th className="l">Service</th>
              <th>{measureText(a)}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.name}>
                <td className="l">
                  <Link className="sx-link" href={`/clusters/${clusterId}/services/${encodeURIComponent(r.name ?? "")}`}>{r.name}</Link>
                </td>
                <td>
                  <span className="sx-cmp">
                    <Bar value={r.value} max={max} />
                    <span style={{ whiteSpace: "nowrap" }}>{valueText(a, r.value)}</span>
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {a.history && (
        <div style={{ marginTop: 20 }}>
          <Chart {...chartOf(a)} series={a.history.series} start={a.history.start} step={a.history.step_seconds} />
          <p className="sx-help">
            The last {a.history.hours === 1 ? "hour" : `${a.history.hours} hours`}, in UTC. Each point covers 5 minutes.
          </p>
        </div>
      )}
    </>
  )
}

export default function InsightsPage() {
  const { id } = useParams<{ id: string }>()
  const [q, setQ] = useState("")
  const [asking, setAsking] = useState(false)
  const [answer, setAnswer] = useState<NLQueryResult | null>(null)
  const [askErr, setAskErr] = useState<string | null>(null)

  const ask = async (text = q) => {
    const question = text.trim()
    if (!question || asking) return
    setAsking(true)
    try {
      const { data } = await api.post<NLQueryResult>(`/clusters/${id}/query`, { question })
      setAnswer(data)
      setAskErr(null)
    } catch (e) {
      // An earlier answer left under a new question would read as its answer.
      setAnswer(null)
      setAskErr(apiErrorDetail(e, "The question could not be answered because the query service did not respond. Try again in a moment."))
    } finally {
      setAsking(false)
    }
  }

  return (
    <ConsolePage title="Ask the metrics">
      <p className="sx-lede">
        Ask about failed requests, response time, traffic, CPU or memory over the last 24 hours at most. Fixed rules turn
        your question into one read-only query, shown with the answer. No model is used, so asking is free.
      </p>
      <form
        className="sx-row"
        style={{ marginTop: 20, maxWidth: 760, flexWrap: "nowrap" }}
        onSubmit={(e) => {
          e.preventDefault()
          void ask()
        }}
      >
        <input
          className="sx-input"
          aria-label="Your question"
          placeholder={EXAMPLES[0]}
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <button type="submit" className="sx-btn primary" disabled={asking || !q.trim()}>
          {asking ? "Asking" : "Ask"}
        </button>
      </form>
      {askErr && <ErrorNote>{askErr}</ErrorNote>}
      {answer && (
        <section className="sx-card" style={{ marginTop: 22, maxWidth: 760 }} aria-live="polite">
          <h2 className="sx-help" style={{ margin: 0, fontWeight: 400 }}>You asked: {answer.question}</h2>
          {answer.executed && !answer.error ? (
            <Answer a={answer} clusterId={id} />
          ) : answer.valid ? (
            <ErrorNote>{answer.error ?? "The query was not run."}</ErrorNote>
          ) : (
            <>
              <p style={{ margin: "6px 0 0", fontSize: 17, fontWeight: 600 }}>That can&apos;t be answered as asked</p>
              <p style={{ margin: "4px 0 0" }}>{answer.error}</p>
            </>
          )}
          {answer.promql && (
            <div style={{ marginTop: 16 }}>
              <div className="sx-help">{answer.executed ? "The query it ran" : "The query"}</div>
              <div className="sx-logbox" style={{ marginTop: 4 }}>{answer.promql}</div>
            </div>
          )}
        </section>
      )}
      <div style={{ marginTop: 22 }}>
        <div className="sx-label">{answer ? "Ask something else" : "Try one of these"}</div>
        <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
          {EXAMPLES.filter((x) => x !== answer?.question).map((x) => (
            <li key={x} style={{ padding: "4px 0" }}>
              <button className="sx-link" disabled={asking} onClick={() => { setQ(x); void ask(x) }}>{x}</button>
            </li>
          ))}
        </ul>
      </div>
    </ConsolePage>
  )
}
