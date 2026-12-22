"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { Chart } from "@/components/console/Chart"
import { IncidentRow } from "@/components/console/IncidentRow"
import { LeadIncident } from "@/components/console/LeadIncident"
import { ServiceTable } from "@/components/console/ServiceTable"
import { auditSentence, readDetails } from "@/lib/audit"
import {
  type Incident,
  type SLO,
  type SLOStatus,
  type ServiceHealth,
  type AuditEvent,
  type Analytics,
  type ClusterTrends,
  type MetricsSnapshot,
  type BudgetView,
  type ServiceBudgets,
  LEVELS,
  budgetHistory,
  budgetView,
  serviceBudgetView,
  apiErrorDetail,
  fmtDateTimeUTC,
  round,
  timeAgo,
} from "@/lib/console"

interface BudgetRow extends BudgetView {
  slo: SLO
}

export default function OverviewPage() {
  const { id } = useParams<{ id: string }>()
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [metrics, setMetrics] = useState<MetricsSnapshot | null>(null)
  // The API's own reason when the metrics request failed, else null.
  const [metricsErr, setMetricsErr] = useState<string | null>(null)
  // null until the first successful load: an empty list is a claim ("no open
  // incidents"), and a failed request has not earned it.
  const [incidents, setIncidents] = useState<Incident[] | null>(null)
  const [services, setServices] = useState<ServiceHealth[] | null>(null)
  const [budgets, setBudgets] = useState<BudgetRow[] | null>(null)
  const [svcBudgets, setSvcBudgets] = useState<ServiceBudgets | null>(null)
  const [audit, setAudit] = useState<AuditEvent[] | null>(null)
  // Why each section's last refresh failed; absent when it succeeded.
  const [failed, setFailed] = useState<Partial<Record<"incidents" | "services" | "slos" | "budgets" | "audit" | "analytics", string>>>({})
  const [analytics, setAnalytics] = useState<Analytics | null>(null)
  const [loading, setLoading] = useState(true)
  const [updatedAt, setUpdatedAt] = useState(0)
  // The last hour behind the signals; null when it could not be read.
  const [trends, setTrends] = useState<ClusterTrends | null>(null)
  const lastSeen = useRef(received)

  const load = useCallback(async () => {
    const [m, inc, svc, slos, bud, aud, ana] = await Promise.allSettled([
      api.get<MetricsSnapshot>(`/clusters/${id}/metrics`),
      api.get<Incident[]>(`/clusters/${id}/incidents`),
      api.get<ServiceHealth[]>(`/clusters/${id}/services`),
      api.get<SLO[]>(`/clusters/${id}/slos`),
      api.get<ServiceBudgets>(`/clusters/${id}/budgets`),
      api.get<AuditEvent[]>(`/clusters/${id}/audit`, { params: { limit: 8 } }),
      api.get<Analytics>(`/clusters/${id}/analytics`),
    ])

    if (m.status === "fulfilled") {
      setMetrics(m.value.data)
      setMetricsErr(null)
    } else setMetricsErr(apiErrorDetail(m.reason, "Could not read metrics from this cluster's Prometheus."))
    if (inc.status === "fulfilled") setIncidents(inc.value.data)
    if (svc.status === "fulfilled") setServices(svc.value.data)
    if (bud.status === "fulfilled") setSvcBudgets(bud.value.data)
    if (aud.status === "fulfilled") setAudit(aud.value.data)
    if (ana.status === "fulfilled") setAnalytics(ana.value.data)
    const why = (r: PromiseSettledResult<unknown>, what: string) =>
      r.status === "rejected" ? apiErrorDetail(r.reason, `Could not load ${what}.`) : undefined
    setFailed({
      incidents: why(inc, "incidents"),
      services: why(svc, "service health"),
      slos: why(slos, "SLOs"),
      budgets: why(bud, "error budgets"),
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

  // A point a minute, so the history loads on its own slower beat.
  useEffect(() => {
    let live = true
    const read = () =>
      api.get<ClusterTrends>(`/clusters/${id}/metrics/trends`).then(
        ({ data }) => live && setTrends(data),
        () => live && setTrends(null),
      )
    void read()
    const t = setInterval(read, 60000)
    return () => {
      live = false
      clearInterval(t)
    }
  }, [id])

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
    msg ? <ErrorNote>{hasData ? `This could not be refreshed, so it shows the last data loaded. ${msg}` : msg}</ErrorNote> : null
  const freshness = useFreshness(updatedAt)

  // First whatever waits on a person, then anything still open, then the latest.
  const newest = (incidents ?? []).slice().sort((x, y) => +new Date(y.created_at) - +new Date(x.created_at))
  const lead =
    newest.find((i) => i.status === "awaiting_approval" || i.status === "pending_acknowledgment") ??
    newest.find((i) => i.status !== "resolved") ??
    newest[0]
  const others = openIncidents.length > 0 ? newest.filter((i) => i.status !== "resolved" && i.id !== lead?.id) : []

  const signal = (k: string, value: number | null | undefined, unit: string, dp: number, warn: number, crit: number, series?: (number | null)[]) => {
    const v = metricsErr ? null : (value ?? null)
    const tone = v === null ? undefined : v >= crit ? "alert" : v >= warn ? "warn" : undefined
    if (trends && series) {
      return (
        <Chart label={k} unit={unit} dp={dp} series={series} start={trends.start} step={trends.step_seconds} height={64}
          floor={warn} limit={{ at: warn, label: `${warn}${unit}` }} now={{ value: v, tone }} />
      )
    }
    return (
      <div className={`sx-sig${tone ? ` ${tone}` : ""}`}>
        <div className="k">{k}</div>
        <div className="v">
          {v === null ? "—" : round(v, dp)}
          {v !== null && <span className="u">{unit}</span>}
        </div>
        {v === null && <div className="d">{metricsErr ? "Could not be read" : "No reading"}</div>}
      </div>
    )
  }

  const budgetRow = (key: string, name: string, remaining: number | null, tone: string, left: string, why: string) => {
    const color = tone === "unknown" ? "var(--ink3)" : `var(--${tone})`
    return (
      <div className="row" key={key}>
        <b>{name}</b>
        <div className="sx-track"><span style={{ width: `${remaining ?? 0}%`, background: color }} /></div>
        <span className="p" style={{ color }}>{left}</span>
        <small>{why}</small>
      </div>
    )
  }

  return (
    <ConsolePage title="Overview" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : (
        <>
          {failNote(failed.incidents, incidents !== null)}
          {incidents !== null && (lead ? (
            <>
              <LeadIncident inc={lead} clusterId={id} nowMs={updatedAt} />
              {openIncidents.length === 0 && (
                <p className="sx-help" style={{ marginTop: 10 }}>
                  Nothing is open. This was the latest incident.{" "}
                  <Link href={`/clusters/${id}/incidents`} className="sx-link">See all {incidents.length}</Link>
                </p>
              )}
            </>
          ) : (
            <Empty>
              No incident has been recorded on this cluster. When an alert arrives, what the agent does about it appears here.
            </Empty>
          ))}

          {others.length > 0 && (
            <>
              <SectionTitle title="Also open" meta={String(others.length)} action={<Link href={`/clusters/${id}/incidents`} className="more">See all incidents</Link>} />
              <div className="sx-list">
                {others.slice(0, 5).map((i) => <IncidentRow key={i.id} inc={i} clusterId={id} />)}
              </div>
            </>
          )}

          <SectionTitle
            title="Health now"
            meta={trends ? "each reading covers 5 minutes; the charts show the last hour" : "measured over the last 5 minutes"}
            action={<Link href={`/clusters/${id}/services`} className="more">See all services</Link>}
          />
          {metricsErr && (
            <ErrorNote>
              {metricsErr}{" "}
              <Link href={`/clusters/${id}/settings`} style={{ color: "inherit" }}>Check the connections</Link>
            </ErrorNote>
          )}
          <div className={trends ? "sx-trends three" : "sx-signals"}>
            {signal("Requests that failed", metrics?.errors, "%", 2, LEVELS.errors.warn, LEVELS.errors.crit, trends?.errors)}
            {signal("Response time, slowest 5%", metrics?.latency, " ms", 0, LEVELS.latency.warn, LEVELS.latency.crit, trends?.latency)}
            {signal("CPU in use", metrics?.cpu, "%", 1, 85, 85, trends?.cpu)}
          </div>
          {failNote(failed.services, services !== null)}
          {services === null ? null : services.length === 0 ? (
            <Empty>
              Prometheus reports no samples with a service label, so there is no per-service health to show.{" "}
              <Link href={`/clusters/${id}/settings`} className="sx-link">Check the connection and metric names</Link>
            </Empty>
          ) : (
            <ServiceTable services={services} clusterId={id} />
          )}

          <SectionTitle
            title="Error budgets"
            meta={svcBudgets?.target_percent != null ? `${svcBudgets.target_percent}% of requests must succeed over ${svcBudgets.window_days} days` : undefined}
            action={<Link href={`/clusters/${id}/slos`} className="more">See SLOs</Link>}
          />
          {failNote(failed.budgets, svcBudgets !== null)}
          {svcBudgets === null ? null : svcBudgets.target_percent === null ? (
            <Empty>
              This cluster has no availability target, so there is no budget to measure and the agent sets severity without one.{" "}
              <Link href={`/clusters/${id}/settings`} className="sx-link">Set a target</Link>
            </Empty>
          ) : svcBudgets.services.length === 0 ? (
            <Empty>Prometheus holds no requests for any service, so no budget can be measured.</Empty>
          ) : (
            <>
              <div className="sx-bud wide">
                {svcBudgets.services.map((s) => {
                  const b = serviceBudgetView(s, svcBudgets.target_percent ?? 100)
                  return budgetRow(s.name, s.name, b.remaining, b.tone, b.left, b.why)
                })}
              </div>
              <p className="sx-help" style={{ marginTop: 12 }}>
                The agent raises an incident&apos;s severity when a service fails faster than this target allows.
                {budgetHistory(svcBudgets) && ` ${budgetHistory(svcBudgets)}`}
              </p>
            </>
          )}
          {failNote(failed.slos, budgets !== null)}
          {budgets !== null && budgets.length > 0 && (
            <div className="sx-bud wide">
              {budgets.map((b) =>
                budgetRow(
                  b.slo.id,
                  b.slo.name,
                  b.remaining,
                  b.tone,
                  b.remaining === null ? "No reading" : `${b.remaining}% left`,
                  `Your SLO: ${b.slo.target}% over ${b.slo.window_days} days`,
                ),
              )}
            </div>
          )}

          <SectionTitle title="Latest actions" action={<Link href={`/clusters/${id}/audit`} className="more">See the audit trail</Link>} />
          {failNote(failed.audit, audit !== null)}
          {audit === null ? null : audit.length === 0 ? (
            <Empty>Neither Sentinel nor a person has acted on this cluster yet.</Empty>
          ) : (
            <div className="sx-chg">
              {audit.slice(0, 6).map((a) => {
                const w = auditSentence(a)
                const d = readDetails(a.details)
                return (
                  <div className="c" key={a.id}>
                    <div className="ct">
                      <span className={`sx-by ${w.who}`}>{w.actor}</span>{" "}
                      {d.incidentId ? <Link href={`/clusters/${id}/incidents/${d.incidentId}`} style={{ color: "inherit" }}>{w.did}</Link> : w.did}
                    </div>
                    <div className="cm" title={fmtDateTimeUTC(a.timestamp)}>
                      {timeAgo(a.timestamp)}
                      {d.permission && `. ${d.permission}`}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
          {analytics && analytics.stats.resolved > 0 && (
            <p className="sx-help" style={{ marginTop: 18 }}>
              Incidents take {analytics.stats.mttr_minutes} minutes to resolve on average.{" "}
              <Link href={`/clusters/${id}/analytics`} className="sx-link">See trends</Link>
            </p>
          )}
        </>
      )}
    </ConsolePage>
  )
}
