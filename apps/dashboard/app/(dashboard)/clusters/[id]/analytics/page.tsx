"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness, Pager, usePaged } from "@/components/console/ui"
import { Bar } from "@/components/console/Chart"
import { Markdown } from "@/components/console/Markdown"
import { SEV, apiErrorDetail, fmtDateTimeUTC, incidentName, incidentService, timeAgo, type Analytics, type Incident, type Recommendations } from "@/lib/console"
import { daily } from "@/lib/chart"
import { ENDINGS, endings, repeats } from "@/lib/patterns"

export default function AnalyticsPage() {
  const { id } = useParams<{ id: string }>()
  const { isAdmin } = useAuth()
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [a, setA] = useState<Analytics | null>(null)
  const [incidents, setIncidents] = useState<Incident[] | null>(null)
  const [incidentsErr, setIncidentsErr] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [recs, setRecs] = useState<Recommendations | null>(null)
  const [recsLoading, setRecsLoading] = useState(true)
  const [generating, setGenerating] = useState(false)
  const [recsErr, setRecsErr] = useState<string | null>(null)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  const lastSeen = useRef(received)

  // Aggregate stats only — cheap, safe to refetch on every incident event.
  const reloadAnalytics = useCallback(async () => {
    try {
      const { data } = await api.get<Analytics>(`/clusters/${id}/analytics`)
      setA(data)
      api.get<Incident[]>(`/clusters/${id}/incidents`).then(
        (r) => {
          setIncidents(r.data)
          setIncidentsErr(null)
        },
        (e) => setIncidentsErr(apiErrorDetail(e, "The API may be unreachable.")),
      )
      setErr(null)
      setUpdatedAt(Date.now())
    } catch (e) {
      setErr(apiErrorDetail(e, "The API may be unreachable."))
    } finally {
      setLoading(false)
    }
  }, [id])

  const load = useCallback(async () => {
    await reloadAnalytics()
    // Reading is free; only the button below pays for a model call.
    try {
      const { data } = await api.get<Recommendations>(`/clusters/${id}/recommendations`)
      setRecs(data)
    } catch (e) {
      setRecsErr(apiErrorDetail(e, "The API may be unreachable. Try again."))
    } finally {
      setRecsLoading(false)
    }
  }, [id, reloadAnalytics])

  const generate = useCallback(async () => {
    setGenerating(true)
    setRecsErr(null)
    try {
      const { data } = await api.post<Recommendations>(`/clusters/${id}/recommendations`)
      setRecs(data)
    } catch (e) {
      setRecsErr(apiErrorDetail(e, "The API may be unreachable. Try again."))
    } finally {
      setGenerating(false)
    }
  }, [id])

  useEffect(() => {
    load()
  }, [load])

  // Refresh the stats the moment an incident opens or resolves.
  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      reloadAnalytics()
    }
  }, [received, reloadAnalytics])

  const freshness = useFreshness(updatedAt)

  const weekLabel = (iso: string) => {
    const d = new Date(`${iso}T00:00:00Z`)
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" })
  }
  // A history of under two weeks is two lonely columns by the week, so it is
  // drawn by the day.
  const opened = incidents?.map((i) => i.created_at)
  const days =
    opened && opened.length > 0 && opened.length === a?.stats.total_incidents &&
    updatedAt - Math.min(...opened.map((o) => Date.parse(o))) < 13 * 86_400_000
      ? daily(opened, 14, updatedAt)
      : null
  const columns = days
    ? days.map((d) => {
        const label = weekLabel(new Date(d.day).toISOString().slice(0, 10))
        return { label, name: label, count: d.count }
      })
    : (a?.weekly_incidents ?? []).map((w) => ({ label: weekLabel(w.week), name: `Week of ${weekLabel(w.week)}`, count: w.count }))
  const tallest = Math.max(1, ...columns.map((c) => c.count))
  const open = a ? a.stats.total_incidents - a.stats.resolved : 0
  const ended = incidents && endings(incidents)
  const fixed = ended?.find((e) => e.ending === "fixed")?.count ?? 0
  const again = incidents && repeats(incidents)
  const paged = usePaged(again || [])

  return (
    <ConsolePage title="Trends and advice" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>The incident history could not be loaded. {err}</ErrorNote>
      ) : !a || a.stats.total_incidents === 0 ? (
        <Empty>There is no history yet. Trends appear here after the first incident.</Empty>
      ) : (
        <>
          <p className="sx-lede" style={{ fontSize: 18, color: "var(--ink)", fontWeight: 600, maxWidth: "44em" }}>
            {a.stats.resolved} of {a.stats.total_incidents} incidents are resolved
            {a.stats.resolved > 0 ? `, in ${a.stats.mttr_minutes} minutes on average` : ""}.{" "}
            {ended ? `The agent's own fix is confirmed in ${fixed}. ` : ""}
            {open > 0 ? `${open} ${open === 1 ? "is" : "are"} still open.` : ""}
          </p>
          {incidentsErr && <ErrorNote>What the agent did in each incident could not be read. {incidentsErr}</ErrorNote>}

          <SectionTitle title={days ? "Incidents each day" : "Incidents each week"} meta={days ? "the last 14 days, UTC" : "weeks start on Monday, UTC"} />
          <div className="sx-cols" role="list" style={{ marginTop: 30 }}>
            {columns.map((c) => (
              <div key={c.label} className="col" role="listitem" tabIndex={0} aria-label={`${c.name}: ${c.count}`}>
                {c.count > 0 && <span className="n">{c.count}</span>}
                <span className="bar" style={{ height: `${(c.count / tallest) * 82}%` }} />
                <span className="tip">{c.name}: {c.count} incident{c.count === 1 ? "" : "s"}</span>
              </div>
            ))}
          </div>
          <div className="sx-colx" aria-hidden>
            {columns.map((c, i) => (
              <span key={c.label}>{(columns.length - 1 - i) % 3 === 0 ? c.label : ""}</span>
            ))}
          </div>

          <div className="sx-two">
            {ended && (
              <div>
                <SectionTitle title="How they ended" />
                <div style={{ marginTop: 8 }}>
                  {ended.map((e) => (
                    <div className="sx-kv" key={e.ending}>
                      <span>{ENDINGS[e.ending]}</span>
                      <span className="sx-cmp"><Bar value={e.count} max={a.stats.total_incidents} /><b style={{ fontWeight: 600 }}>{e.count}</b></span>
                    </div>
                  ))}
                </div>
              </div>
            )}
            <div>
              <SectionTitle title="How severe they were" />
              <div style={{ marginTop: 8 }}>
                {a.severity_distribution.map((s) => (
                  <div className="sx-kv" key={s.severity}>
                    <span>{SEV[s.severity.toLowerCase() as keyof typeof SEV]?.label ?? s.severity}</span>
                    <span className="sx-cmp"><Bar value={s.count} max={a.stats.total_incidents} /><b style={{ fontWeight: 600 }}>{s.count}</b></span>
                  </div>
                ))}
              </div>
            </div>
          </div>

          {again && (
            <>
              <SectionTitle title="Alerts that keep coming back" meta="a fix used again and again means the cause is still there" />
              {again.length === 0 ? (
                <Empty>No alert has repeated.</Empty>
              ) : (
                <div className="sx-tblwrap">
                  <table className="sx-tbl">
                    <thead>
                      <tr>
                        <th className="l">Alert</th>
                        <th>Times</th>
                        {ended && <th className="l">What the agent changed</th>}
                        <th>Latest</th>
                      </tr>
                    </thead>
                    <tbody>
                      {paged.rows.map((t) => (
                        <tr key={t.title}>
                          <td className="l">
                            <b style={{ fontWeight: 600 }}>{incidentName(t.title)}</b>
                            <div style={{ color: "var(--ink3)", fontSize: 13 }}>{incidentService(t.title) ?? "Service not named"}</div>
                          </td>
                          <td><span className="sx-cmp"><Bar value={t.count} max={again[0].count} />{t.count}</span></td>
                          {ended && (
                            <td className="l">
                              {t.fixes.length === 0 ? (
                                <span style={{ color: "var(--ink3)" }}>Nothing on record</span>
                              ) : (
                                t.fixes.map((f) => (
                                  <div key={f.what}>
                                    {f.what} {f.times === 1 ? "once" : `${f.times} times`}
                                    <span style={{ color: "var(--ink3)" }}>
                                      {f.held === 0 ? ", recovery not confirmed" : f.held === f.times ? `, recovery confirmed${f.times > 1 ? " each time" : ""}` : `, recovery confirmed in ${f.held}`}
                                    </span>
                                  </div>
                                ))
                              )}
                            </td>
                          )}
                          <td style={{ whiteSpace: "nowrap" }}>
                            <Link className="sx-link" href={`/clusters/${id}/incidents/${t.latest.id}`} aria-label={`Open the latest ${incidentName(t.title)}`}>{timeAgo(t.latest.at)}</Link>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <Pager {...paged} what="alerts" />
                </div>
              )}
            </>
          )}

          <SectionTitle title="Advice from the agent" meta="written from the last 30 days of incidents" />
          {recsLoading || generating ? (
            <Spinner />
          ) : (
            <>
              {recsErr && <ErrorNote>The advice could not be loaded. {recsErr}</ErrorNote>}
              {recs?.recommendations ? (
                <div className="sx-card" style={{ marginTop: 12 }}>
                  <Markdown text={recs.recommendations} />
                  {recs.generated_at && <p className="sx-help" style={{ marginTop: 16 }}>Written {fmtDateTimeUTC(recs.generated_at)} UTC</p>}
                  {recs.unavailable && <p className="sx-help crit" role="alert">{recs.unavailable}</p>}
                  {isAdmin && recs.stats.total > 0 && (
                    <div className="sx-btnrow" style={{ alignItems: "center" }}>
                      <button type="button" className="sx-btn small" onClick={generate}>Write it again</button>
                      <span className="sx-help" style={{ margin: 0 }}>Uses paid model calls and replaces this</span>
                    </div>
                  )}
                </div>
              ) : (
                <div className="sx-empty">
                  {recs?.unavailable ?? "The agent can read what caused these incidents and which fixes held, then suggest what to fix for good. The advice is kept here."}
                  <div className="sx-btnrow" style={{ alignItems: "center" }}>
                    {isAdmin && <button type="button" className="sx-btn primary" onClick={generate}>Write advice</button>}
                    <span className="sx-help" style={{ margin: 0 }}>{isAdmin ? "Uses paid model calls" : "Only admins can ask for it, because it uses paid model calls."}</span>
                  </div>
                </div>
              )}
            </>
          )}
        </>
      )}
    </ConsolePage>
  )
}
