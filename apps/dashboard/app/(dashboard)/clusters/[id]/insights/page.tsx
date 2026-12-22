"use client"

import { useState } from "react"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { ConsolePage } from "@/components/console/ConsolePage"
import { Bar } from "@/components/console/Chart"
import { ErrorNote } from "@/components/console/ui"
import { apiErrorDetail, type NLQueryResult } from "@/lib/console"

interface PromSample {
  metric?: Record<string, string>
  value?: [number, string]
}

function fmtValue(raw: string | undefined, unit: string | null | undefined): string {
  const n = Number(raw)
  if (raw === undefined || Number.isNaN(n)) return raw ?? "—"
  const v = Math.abs(n) >= 100 ? n.toFixed(0) : Math.abs(n) >= 1 ? n.toFixed(2) : n.toPrecision(3)
  return unit ? `${v} ${unit}` : v
}

function labelsOf(row: PromSample): string {
  const labels = Object.entries(row.metric ?? {}).filter(([k]) => k !== "__name__")
  if (labels.length === 0) return "Everything together"
  return labels.length === 1 ? labels[0][1] : labels.map(([k, v]) => `${k} ${v}`).join(", ")
}

// This page used to also render "Continuous health" and "Recent sweeps" from
// health snapshots on the insights stream. Their publisher, the platform pull
// monitor, was removed when the client's Alertmanager became authoritative, so
// both sections waited forever under a LIVE badge. Per-service health lives on
// the Services page, which reads Prometheus directly.
const EXAMPLES = [
  "p95 latency for checkout-service over the last hour",
  "error rate for each service over the last 30 minutes",
  "traffic for the whole cluster over the last 24 hours",
  "memory use of payment-service",
]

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
      setAskErr(apiErrorDetail(e, "The question could not be answered because the query service did not respond. Try again in a moment."))
    } finally {
      setAsking(false)
    }
  }

  const samples = Array.isArray(answer?.data) ? (answer.data as PromSample[]) : []

  return (
    <ConsolePage title="Ask the metrics">
      <p className="sx-lede">
        Ask about error rate, latency, traffic, CPU or memory, for one service or the whole cluster, over the last 24
        hours at most. You see the exact query it ran, and it can only read.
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
      {!answer && !askErr && (
        <div style={{ marginTop: 22 }}>
          <div className="sx-label">Try one of these</div>
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {EXAMPLES.map((x) => (
              <li key={x} style={{ padding: "4px 0" }}>
                <button className="sx-link" disabled={asking} onClick={() => { setQ(x); void ask(x) }}>{x}</button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {askErr && <ErrorNote>{askErr}</ErrorNote>}
      {answer && (
        <section className="sx-card" style={{ marginTop: 22, maxWidth: 760 }} aria-live="polite">
          <h2 style={{ margin: 0, fontSize: 17, fontWeight: 650 }}>{answer.question || q}</h2>
          <p className="sx-help" style={{ marginTop: 2 }}>
            {!answer.valid
              ? "Not run, because the query failed its check"
              : answer.executed
                ? answer.service ? `Read from ${answer.service}` : "Read from the whole cluster"
                : "The query passed its check but was not run"}
          </p>
          {answer.error ? (
            <ErrorNote>{answer.error}</ErrorNote>
          ) : answer.executed && Array.isArray(answer.data) ? (
            samples.length === 0 ? (
              <div className="sx-empty">Prometheus has no data for this. Check the service name, or try a longer window.</div>
            ) : samples.length === 1 ? (
              <p style={{ fontSize: 30, fontWeight: 650, letterSpacing: "-.02em", margin: "14px 0 4px" }}>{fmtValue(samples[0].value?.[1], answer.unit)}</p>
            ) : (
              <table className="sx-tbl">
                <thead>
                  <tr>
                    <th className="l">Measured for</th>
                    <th>Value</th>
                  </tr>
                </thead>
                <tbody>
                  {samples.map((row, i) => (
                    <tr key={i}>
                      <td className="l">{labelsOf(row)}</td>
                      <td>
                        <span className="sx-cmp" style={{ gridTemplateColumns: "90px 12ch" }}>
                          <Bar value={Number(row.value?.[1]) || 0} max={Math.max(...samples.map((x) => Number(x.value?.[1]) || 0))} />
                          {fmtValue(row.value?.[1], answer.unit)}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )
          ) : null}
          {answer.promql && (
            <div style={{ marginTop: 16 }}>
              <div className="sx-help">The query</div>
              <div className="sx-logbox" style={{ marginTop: 4 }}>{answer.promql}</div>
            </div>
          )}
        </section>
      )}
    </ConsolePage>
  )
}
