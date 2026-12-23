"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness, Pager, usePaged } from "@/components/console/ui"
import { type AuditEvent, apiErrorDetail, fmtDateTimeUTC, timeAgo } from "@/lib/console"
import { auditRecord, auditSentence, byDay, outcomeTone, readDetails } from "@/lib/audit"

const PAGE = 100
// The API caps one request at 500 rows.
const MAX_ROWS = 500

function FullRecord({ json }: { json: Record<string, unknown> }) {
  const { facts, readings } = auditRecord(json)
  return (
    <div className="sx-record">
      <dl>
        {facts.map((f) => (
          <div key={f.label}>
            <dt>{f.label}</dt>
            <dd>{f.code ? <code>{f.text}</code> : f.text}</dd>
          </div>
        ))}
      </dl>
      {readings.map((r) => (
        <table className="sx-tbl" key={r.container}>
          <caption>What it read from {r.container}</caption>
          <thead><tr><th className="l">Setting</th><th className="l">Value</th></tr></thead>
          <tbody>
            {r.rows.map((x) => <tr key={x.name}><td className="l">{x.name}</td><td className="l">{x.value}</td></tr>)}
          </tbody>
        </table>
      ))}
      <details className="sx-raw">
        <summary>Show the record exactly as stored</summary>
        <pre className="sx-logbox">{JSON.stringify(json, null, 2)}</pre>
      </details>
    </div>
  )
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
      setErr(apiErrorDetail(e, "The audit trail could not be loaded. The API may be unreachable; this page retries every 30 seconds."))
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
  const paged = usePaged(events)

  return (
    <ConsolePage title="Audit trail" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>{err}</ErrorNote>
      ) : events.length === 0 ? (
        <Empty>Nothing is on record yet. Every change Sentinel or a person makes to this cluster will be listed here.</Empty>
      ) : (
        <>
          <p className="sx-lede">
            Every action taken on this cluster, who took it and what allowed it.{" "}
            {events.length < limit ? `${events.length} in total.` : `Showing the latest ${events.length}.`}
          </p>
          {byDay(paged.rows).map((g) => (
            <section key={g.day}>
              <SectionTitle title={g.day} />
              <ul className="sx-list">
                {g.rows.map((a) => {
                  const d = readDetails(a.details)
                  const w = auditSentence(a)
                  return (
                    <li key={a.id} className="sx-rec">
                      <div>
                        <span className={`sx-by ${w.who}`}>{w.actor}</span> <b>{w.did}</b>
                        {d.permission && <div className="m">{d.permission}</div>}
                        {d.line && <div className="m">{d.line}</div>}
                        {d.command && <div className="sx-logbox">{d.command}</div>}
                        <div className="acts">
                          {d.incidentId && <Link href={`/clusters/${id}/incidents/${d.incidentId}`} className="sx-link">Open the incident</Link>}
                          {d.json && (
                            <details className="sx-raw">
                              <summary>Full record</summary>
                              <FullRecord json={d.json} />
                            </details>
                          )}
                        </div>
                      </div>
                      <div className="when">
                        <span className={`sx-badge ${outcomeTone(a.outcome)}`}>{a.outcome ? a.outcome.charAt(0) + a.outcome.slice(1).toLowerCase().replace(/_/g, " ") : "No outcome recorded"}</span>
                        <span title={timeAgo(a.timestamp)}>{fmtDateTimeUTC(a.timestamp)}</span>
                      </div>
                    </li>
                  )
                })}
              </ul>
            </section>
          ))}
          <Pager {...paged} what="entries" />
          {paged.page === paged.pages && events.length >= limit && limit < MAX_ROWS && (
            <button className="sx-btn" style={{ marginTop: 12 }} onClick={() => setLimit((n) => Math.min(MAX_ROWS, n + PAGE))}>
              Load {Math.min(PAGE, MAX_ROWS - limit)} older
            </button>
          )}
        </>
      )}
    </ConsolePage>
  )
}
