"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { type AuditEvent, apiErrorDetail, fmtDateTimeUTC } from "@/lib/console"

const PAGE = 100
// The API caps one request at 500 rows.
const MAX_ROWS = 500

/** The parts of an audit row's `details` worth showing inline. Agent actions
 *  store the executor's JSON record; user actions store a plain sentence. */
function readDetails(raw: string | null): { incidentId: string | null; line: string | null; json: Record<string, unknown> | null } {
  if (!raw) return { incidentId: null, line: null, json: null }
  try {
    const parsed: unknown = JSON.parse(raw)
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const d = parsed as Record<string, unknown>
      const str = (k: string) => (typeof d[k] === "string" && d[k] ? (d[k] as string) : null)
      const parts = [
        str("gate_decision") && `gate ${str("gate_decision")}`,
        str("mode"),
        d.human_approved === true ? "human approved" : d.human_approved === false ? "no human approval" : null,
        str("execution_detail"),
      ].filter(Boolean)
      return { incidentId: str("incident_id"), line: parts.length ? parts.join(" · ") : null, json: d }
    }
  } catch {
    // Not JSON: a plain sentence, shown as written.
  }
  return { incidentId: null, line: raw, json: null }
}

function outcomeTone(outcome: string | null): string {
  if (!outcome) return "neutral"
  if (["EXECUTED", "SUCCESS"].includes(outcome)) return "ok"
  if (["FAILED", "ERROR", "REFUSED", "BLOCKED", "DENIED"].includes(outcome)) return "crit"
  return "neutral"
}

export default function AuditPage() {
  const { id } = useParams<{ id: string }>()
  // Audit rows are written as the agent acts, so an incident lifecycle event is a
  // reliable cue that new entries exist — refetch on it.
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [events, setEvents] = useState<AuditEvent[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [limit, setLimit] = useState(PAGE)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  const lastSeen = useRef(received)

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<AuditEvent[]>(`/clusters/${id}/audit`, { params: { limit } })
      setEvents(data)
      setErr(null)
      setUpdatedAt(Date.now())
    } catch (e) {
      setErr(apiErrorDetail(e, "Couldn’t load the audit trail — the API may be unreachable."))
    } finally {
      setLoading(false)
    }
  }, [id, limit])

  useEffect(() => {
    load()
    const t = setInterval(load, 30000)
    return () => clearInterval(t)
  }, [load])

  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      load()
    }
  }, [received, load])

  const freshness = useFreshness(updatedAt)

  return (
    <ConsolePage title="Audit trail" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>{err}</ErrorNote>
      ) : events.length === 0 ? (
        <Empty>No audit events recorded for this cluster yet.</Empty>
      ) : (
        <>
          <SectionTitle
            title="Activity"
            meta={events.length < limit ? `all ${events.length} events` : `latest ${events.length} events`}
          />
          <table className="sx-tbl">
            <thead>
              <tr>
                <th className="l">Time UTC</th>
                <th className="l">Actor</th>
                <th className="l">Action</th>
                <th className="l">Target</th>
                <th>Outcome</th>
              </tr>
            </thead>
            <tbody>
              {events.map((a) => {
                const d = readDetails(a.details)
                return (
                <tr key={a.id}>
                  <td className="l sx-mono" style={{ color: "var(--ink2)", whiteSpace: "nowrap" }}>
                    {fmtDateTimeUTC(a.timestamp)}
                  </td>
                  <td className="l">
                    <span className="sx-badge sel">{a.actor_id ?? a.actor_type ?? "system"}</span>
                  </td>
                  <td className="l">
                    {a.action_type}
                    {d.line && <div style={{ fontSize: 11, color: "var(--ink2)", marginTop: 2 }}>{d.line}</div>}
                    {d.incidentId && (
                      <Link href={`/clusters/${id}/incidents/${d.incidentId}`} style={{ fontSize: 11, textDecoration: "underline" }}>
                        incident {d.incidentId.slice(0, 8)} →
                      </Link>
                    )}
                    {d.json && (
                      <details>
                        <summary className="sx-tracesum">full record</summary>
                        <pre className="sx-mono" style={{ fontSize: 10.5, whiteSpace: "pre-wrap" }}>{JSON.stringify(d.json, null, 2)}</pre>
                      </details>
                    )}
                  </td>
                  <td className="l" style={{ color: "var(--ink2)" }}>
                    {a.resource_target ?? "—"}
                  </td>
                  <td>
                    <span className={`sx-badge ${outcomeTone(a.outcome)}`}>{a.outcome ?? "—"}</span>
                  </td>
                </tr>
                )
              })}
            </tbody>
          </table>
          {events.length >= limit && limit < MAX_ROWS && (
            <button className="sx-btn" style={{ marginTop: 12 }} onClick={() => setLimit((n) => Math.min(MAX_ROWS, n + PAGE))}>
              Load {Math.min(PAGE, MAX_ROWS - limit)} older
            </button>
          )}
        </>
      )}
    </ConsolePage>
  )
}
