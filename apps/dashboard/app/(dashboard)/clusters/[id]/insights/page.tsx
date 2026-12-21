"use client"

import { useState } from "react"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Empty, ErrorNote } from "@/components/console/ui"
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

// This page used to also render "Continuous health" and "Recent sweeps" from
// health snapshots on the insights stream. Their publisher, the platform pull
// monitor, was removed when the client's Alertmanager became authoritative, so
// both sections waited forever under a LIVE badge. Per-service health lives on
// the Services page, which reads Prometheus directly.
export default function InsightsPage() {
  const { id } = useParams<{ id: string }>()
  const [q, setQ] = useState("")
  const [asking, setAsking] = useState(false)
  const [answer, setAnswer] = useState<NLQueryResult | null>(null)
  const [askErr, setAskErr] = useState<string | null>(null)

  const ask = async () => {
    const question = q.trim()
    if (!question || asking) return
    setAsking(true)
    try {
      const { data } = await api.post<NLQueryResult>(`/clusters/${id}/query`, { question })
      setAnswer(data)
      setAskErr(null)
    } catch (e) {
      setAskErr(apiErrorDetail(e, "Couldn’t reach the query service — try again in a moment."))
    } finally {
      setAsking(false)
    }
  }

  return (
    <ConsolePage title="Live insights">
      <SectionTitle title="Ask a metric question" meta="from this cluster’s metrics profile · read-only" />
      <p style={{ fontSize: 12, color: "var(--ink2)", maxWidth: 640, margin: "8px 0 0" }}>
        Error rate, error count, latency (p50/p95/p99), traffic, or CPU/memory — for the whole cluster or one
        service, over a window up to 24h. The query is built from the metric names saved in Settings → AI &amp; metrics
        and checked before it runs.
      </p>
      <div style={{ display: "flex", gap: 8, marginTop: 12, maxWidth: 640 }}>
        <input
          className="sx-input"
          aria-label="Ask a metric question"
          placeholder="e.g. p95 latency for checkout over the last hour"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && ask()}
        />
        <button className="sx-btn primary" style={{ maxWidth: 120 }} onClick={ask} disabled={asking || !q.trim()}>
          {asking ? "Asking…" : "Ask"}
        </button>
      </div>
      {askErr && <ErrorNote>{askErr}</ErrorNote>}
      {answer && (
        <div className="sx-card" style={{ marginTop: 12, maxWidth: 640 }}>
          {answer.promql && (
            <div className="sx-mono" style={{ fontSize: 12, color: answer.valid ? "var(--ink)" : "var(--crit)", wordBreak: "break-all" }}>
              {answer.promql}
            </div>
          )}
          <div className="sx-mono" style={{ fontSize: 10.5, color: "var(--ink3)", marginTop: 4 }}>
            {answer.valid ? "checked" : "not run: failed the check"}
            {answer.valid && (answer.executed ? " · ran" : " · not run")}
            {answer.valid && ` · ${answer.service ? `service ${answer.service}` : "whole cluster"}`}
          </div>
          {answer.error ? (
            <div style={{ marginTop: 8, fontSize: 12, color: "var(--crit)" }}>{answer.error}</div>
          ) : answer.executed && Array.isArray(answer.data) ? (
            (answer.data as PromSample[]).length === 0 ? (
              <Empty>Prometheus returned no series for this query.</Empty>
            ) : (
              <table className="sx-tbl" style={{ marginTop: 8 }}>
                <thead>
                  <tr>
                    <th className="l">Series</th>
                    <th>Value</th>
                  </tr>
                </thead>
                <tbody>
                  {(answer.data as PromSample[]).map((row, i) => {
                    const labels = Object.entries(row.metric ?? {}).filter(([k]) => k !== "__name__")
                    return (
                      <tr key={i}>
                        <td className="l sx-mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                          {labels.length ? labels.map(([k, v]) => `${k}="${v}"`).join(", ") : "(aggregate)"}
                        </td>
                        <td className="sx-mono">{fmtValue(row.value?.[1], answer.unit)}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )
          ) : null}
        </div>
      )}
    </ConsolePage>
  )
}
