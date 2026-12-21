"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams, useRouter } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, Sparkline, useFreshness } from "@/components/console/ui"
import {
  type Incident,
  type SLO,
  type SLOStatus,
  type ServiceHealth,
  type AuditEvent,
  type Analytics,
  type MetricsSnapshot,
  type BudgetView,
  budgetView,
  apiErrorDetail,
  sev,
  statusBadge,
  timeAgo,
  elapsed,
  round,
  errCls,
} from "@/lib/console"

interface BudgetRow extends BudgetView {
  slo: SLO
}

export default function OverviewPage() {
  const { id } = useParams<{ id: string }>()
  const router = useRouter()
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [metrics, setMetrics] = useState<MetricsSnapshot | null>(null)
  // The API's own reason when the metrics request failed, else null.
  const [metricsErr, setMetricsErr] = useState<string | null>(null)
  // null until the first successful load: an empty list is a claim ("no open
  // incidents"), and a failed request has not earned it.
  const [incidents, setIncidents] = useState<Incident[] | null>(null)
  const [services, setServices] = useState<ServiceHealth[] | null>(null)
  const [budgets, setBudgets] = useState<BudgetRow[] | null>(null)
  const [audit, setAudit] = useState<AuditEvent[] | null>(null)
  // Why each section's last refresh failed; absent when it succeeded.
  const [failed, setFailed] = useState<Partial<Record<"incidents" | "services" | "slos" | "audit" | "analytics", string>>>({})
  const [analytics, setAnalytics] = useState<Analytics | null>(null)
  const [loading, setLoading] = useState(true)
  const [updatedAt, setUpdatedAt] = useState(0)
  // Rolling client-side history so the golden signals show a live trend, not just
  // a current value — captures a spike as it happens while you watch.
  const [hist, setHist] = useState<{ errors: number[]; latency: number[]; cpu: number[] }>({ errors: [], latency: [], cpu: [] })
  const lastSeen = useRef(received)

  const load = useCallback(async () => {
    const [m, inc, svc, slos, aud, ana] = await Promise.allSettled([
      api.get<MetricsSnapshot>(`/clusters/${id}/metrics`),
      api.get<Incident[]>(`/clusters/${id}/incidents`),
      api.get<ServiceHealth[]>(`/clusters/${id}/services`),
      api.get<SLO[]>(`/clusters/${id}/slos`),
      api.get<AuditEvent[]>(`/clusters/${id}/audit`, { params: { limit: 8 } }),
      api.get<Analytics>(`/clusters/${id}/analytics`),
    ])

    if (m.status === "fulfilled") {
      const md = m.value.data
      setMetrics(md)
      setMetricsErr(null)
      // A missing reading is a gap in the trend, not a zero.
      const push = (series: number[], v: number | null) => (v === null ? series : [...series, v].slice(-30))
      setHist((h) => ({
        errors: push(h.errors, md.errors),
        latency: push(h.latency, md.latency),
        cpu: push(h.cpu, md.cpu),
      }))
    } else setMetricsErr(apiErrorDetail(m.reason, "Could not read metrics from this cluster's Prometheus."))
    if (inc.status === "fulfilled") setIncidents(inc.value.data)
    if (svc.status === "fulfilled") setServices(svc.value.data)
    if (aud.status === "fulfilled") setAudit(aud.value.data)
    if (ana.status === "fulfilled") setAnalytics(ana.value.data)
    const why = (r: PromiseSettledResult<unknown>, what: string) =>
      r.status === "rejected" ? apiErrorDetail(r.reason, `Could not load ${what}.`) : undefined
    setFailed({
      incidents: why(inc, "incidents"),
      services: why(svc, "service health"),
      slos: why(slos, "SLOs"),
      audit: why(aud, "recent changes"),
      analytics: why(ana, "analytics"),
    })

    if (slos.status === "fulfilled") {
      const rows = await Promise.all(
        slos.value.data.map(async (s) => {
          try {
            const { data } = await api.get<SLOStatus>(`/clusters/${id}/slos/${s.id}/status`)
            return { slo: s, ...budgetView(data) }
          } catch {
            return { slo: s, ...budgetView(null) }
          }
        }),
      )
      setBudgets(rows)
    }
    setUpdatedAt(Date.now())
    setLoading(false)
  }, [id])

  useEffect(() => {
    const initial = setTimeout(() => void load(), 0)
    const t = setInterval(load, 15000)
    return () => {
      clearTimeout(initial)
      clearInterval(t)
    }
  }, [load])

  // Refetch the moment an incident opens or resolves, so the open-incident count
  // and the affected service surface without waiting for the interval.
  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      const refresh = setTimeout(() => void load(), 0)
      return () => clearTimeout(refresh)
    }
  }, [received, load])

  const openIncidents = (incidents ?? []).filter((i) => i.status !== "resolved")
  const failNote = (msg: string | undefined, hasData: boolean) =>
    msg ? (
      <div className="sx-empty" style={{ borderColor: "var(--crit-t)", color: "var(--crit)", marginBottom: 10, textAlign: "left" }}>
        {hasData ? `Refresh failed — showing the last data loaded. ${msg}` : msg}
      </div>
    ) : null
  const freshness = useFreshness(updatedAt)

  const signal = (k: string, value: string, unit: string | null, detail: string, tone?: "alert" | "warn", series?: number[]) => (
    <div className={`sx-sig${tone ? ` ${tone}` : ""}`}>
      <div className="k">{k}</div>
      <div className="v">
        {value}
        {unit && <span className="u">{unit}</span>}
      </div>
      {series && series.length >= 2 && (
        <div style={{ margin: "4px 0 2px" }}>
          <Sparkline series={series} tone={tone === "alert" ? "crit" : tone === "warn" ? "warn" : "neutral"} width={104} height={20} />
        </div>
      )}
      <div className="d">{detail}</div>
    </div>
  )

  return (
    <ConsolePage title="Overview" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : (
        <>
          {metricsErr && (
            <div className="sx-empty" style={{ borderColor: "var(--crit-t)", color: "var(--crit)", marginBottom: 14, textAlign: "left" }}>
              {metricsErr}{" "}
              <Link href={`/clusters/${id}/settings`} style={{ textDecoration: "underline" }}>Check connections →</Link>
            </div>
          )}
          <div className="sx-signals">
            {signal(
              "Error rate",
              metricsErr ? "—" : round(metrics?.errors ?? null, 2),
              metricsErr ? null : "%",
              metricsErr ? "unavailable" : "5xx / total · 5m",
              metricsErr ? undefined : (metrics?.errors ?? 0) >= 5 ? "alert" : (metrics?.errors ?? 0) >= 1 ? "warn" : undefined,
              hist.errors,
            )}
            {signal(
              "p95 latency",
              metricsErr ? "—" : round(metrics?.latency ?? null, 0),
              metricsErr ? null : "ms",
              "request duration · 5m",
              metricsErr ? undefined : (metrics?.latency ?? 0) >= 1000 ? "alert" : (metrics?.latency ?? 0) >= 500 ? "warn" : undefined,
              hist.latency,
            )}
            {signal(
              "CPU saturation",
              metricsErr ? "—" : round(metrics?.cpu ?? null, 1),
              metricsErr ? null : "%",
              "avg container · 5m",
              !metricsErr && (metrics?.cpu ?? 0) >= 85 ? "alert" : undefined,
              hist.cpu,
            )}
            {incidents === null
              ? signal("Open incidents", "—", null, failed.incidents ? "could not load" : "loading")
              : signal("Open incidents", String(openIncidents.length), null, openIncidents.length ? "needs attention" : "none open", openIncidents.length ? "alert" : undefined)}
            {analytics && analytics.stats.resolved > 0
              ? signal("MTTR · all time", String(analytics.stats.mttr_minutes), "min", `${analytics.stats.resolution_rate_pct}% resolved`)
              : signal("MTTR · all time", "—", null, analytics ? "nothing resolved yet" : failed.analytics ? "could not load" : "no data")}
          </div>

          <SectionTitle
            title="Service health"
            meta={services ? `${services.length} service${services.length === 1 ? "" : "s"}` : undefined}
            action={
              <Link href={`/clusters/${id}/services`} className="more">
                All services →
              </Link>
            }
          />
          {failNote(failed.services, services !== null)}
          {services === null ? null : services.length === 0 ? (
            <Empty>
              No service metrics yet. Prometheus reports no service-labelled samples.{" "}
              <Link href={`/clusters/${id}/settings`} style={{ textDecoration: "underline" }}>Review connections &amp; metric names →</Link>
            </Empty>
          ) : (
            <table className="sx-tbl">
              <thead>
                <tr>
                  <th className="l">Service</th>
                  <th>Status</th>
                  <th>Req/s</th>
                  <th>Err %</th>
                  <th>p95</th>
                  <th>p99</th>
                </tr>
              </thead>
              <tbody>
                {services.map((s) => (
                  <tr key={s.name} className="click" onClick={() => router.push(`/clusters/${id}/services/${encodeURIComponent(s.name)}`)}>
                    <td className="l">
                      <div className="sx-statc">
                        <span className={`sx-sq ${s.status}`} />
                        <span className="sx-svcn">
                          {s.name}
                          <small>{s.workload}</small>
                        </span>
                      </div>
                    </td>
                    <td>
                      <span className={`sx-badge ${s.status}`}>{s.status === "ok" ? "Healthy" : s.status === "warn" ? "Degraded" : "Critical"}</span>
                    </td>
                    <td>{round(s.rps, 1)}</td>
                    <td className={errCls(s.error_pct)}>{round(s.error_pct, 2)}</td>
                    <td className={(s.p95_ms ?? 0) >= 1000 ? "bad" : ""}>{s.p95_ms === null ? "—" : `${s.p95_ms}ms`}</td>
                    <td>{s.p99_ms === null ? "—" : `${s.p99_ms}ms`}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}

          <div className="sx-two">
            <div>
              <SectionTitle
                title="Active incidents"
                action={
                  <Link href={`/clusters/${id}/incidents`} className="more">
                    All →
                  </Link>
                }
              />
              {failNote(failed.incidents, incidents !== null)}
              {incidents === null ? null : openIncidents.length === 0 ? (
                <Empty>No open incidents.</Empty>
              ) : (
                openIncidents.map((i) => {
                  const sv = sev(i.severity)
                  const sb = statusBadge(i.status, i.summary)
                  return (
                    <Link key={i.id} href={`/clusters/${id}/incidents/${i.id}`} className="sx-inc">
                      <div className={`sv ${sv.cls}`}>{sv.label}</div>
                      <div className="b2">
                        <div className="t">{i.title}</div>
                        <div className="m">
                          {i.id.slice(0, 8)} · opened {timeAgo(i.created_at)}
                        </div>
                      </div>
                      <div className="clock">
                        <small>{sb.label}</small>
                        {elapsed(i.created_at)}
                      </div>
                    </Link>
                  )
                })
              )}
            </div>

            <div>
              <SectionTitle title="Error budgets" meta="across each SLO's window" />
              {failNote(failed.slos, budgets !== null)}
              {budgets === null ? null : budgets.length === 0 ? (
                <Empty>No SLOs defined yet.</Empty>
              ) : (
                <div className="sx-bud">
                  {budgets.map((b) => (
                    <div className="row" key={b.slo.id}>
                      <div className="rt">
                        <span>{b.slo.name}</span>
                        <span className="p" style={{ color: b.tone === "unknown" ? "var(--ink3)" : `var(--${b.tone})` }}>
                          {b.remaining === null ? b.note : `${b.remaining}%`}
                        </span>
                      </div>
                      <div className="sx-track">
                        <span style={{ width: `${b.remaining ?? 0}%`, background: b.tone === "unknown" ? "var(--ink3)" : `var(--${b.tone})` }} />
                      </div>
                      <small>
                        target {b.slo.target}% · {b.slo.window_days}d window
                      </small>
                    </div>
                  ))}
                </div>
              )}

              <SectionTitle title="Recent changes" meta="audit" />
              {failNote(failed.audit, audit !== null)}
              {audit === null ? null : audit.length === 0 ? (
                <Empty>No recent activity.</Empty>
              ) : (
                <div className="sx-chg">
                  {audit.map((a) => (
                    <div className="c" key={a.id}>
                      <div className="mk">{timeAgo(a.timestamp)}</div>
                      <div>
                        <div className="ct">{a.action_type}</div>
                        <div className="cm">
                          {a.actor_id ?? a.actor_type ?? "system"}
                          {a.resource_target ? ` · ${a.resource_target}` : ""}
                          {a.outcome ? ` · ${a.outcome}` : ""}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </>
      )}
    </ConsolePage>
  )
}
