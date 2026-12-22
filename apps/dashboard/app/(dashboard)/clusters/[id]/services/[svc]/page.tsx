"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { type ServiceHealth, type ServiceTrends, type Incident, apiErrorDetail, incidentService, sev, statusBadge, timeAgo, elapsed, round, trendLines } from "@/lib/console"

interface TrendProps {
  label: string
  unit: string
  dp: number
  series: (number | null)[]
  start: number
  step: number
}

/** One measure's last hour. Pointing at the plot reads out that minute. */
function Trend({ label, unit, dp, series, start, step }: TrendProps) {
  const [at, setAt] = useState<number | null>(null)
  const { lines, peak } = trendLines(series, 300, 40)
  const latest = series.findLast((v) => v !== null) ?? null
  const summary = peak === null ? "no readings" : `peak ${round(peak, dp)}${unit} · latest ${round(latest, dp)}${unit}`
  const pointed = at === null ? null : series[at]
  const readout =
    at === null
      ? summary
      : `${new Date((start + at * step) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })} · ${
          pointed === null ? "no reading" : `${round(pointed, dp)}${unit}`
        }`
  const x = at === null ? 0 : (at / Math.max(1, series.length - 1)) * 300
  return (
    <div style={{ padding: "10px 0" }}>
      <div className="sx-kv" style={{ padding: 0, border: "none" }}>
        <span className="k">{label}</span>
        <span className="v">{readout}</span>
      </div>
      <svg
        role="img"
        aria-label={`${label}, last hour: ${summary}`}
        viewBox="0 0 300 40"
        preserveAspectRatio="none"
        style={{ display: "block", width: "100%", height: 40, marginTop: 6, borderBottom: "1px solid var(--rule)" }}
        onPointerMove={(e) => {
          const box = e.currentTarget.getBoundingClientRect()
          const i = Math.round(((e.clientX - box.left) / box.width) * (series.length - 1))
          setAt(Math.min(series.length - 1, Math.max(0, i)))
        }}
        onPointerLeave={() => setAt(null)}
      >
        <rect width="300" height="40" fill="transparent" />
        {at !== null && <line x1={x} x2={x} y1="0" y2="40" stroke="var(--rule2)" vectorEffect="non-scaling-stroke" />}
        {lines.map((points, i) => (
          <polyline key={i} fill="none" stroke="var(--sel)" strokeWidth="2" vectorEffect="non-scaling-stroke" points={points} />
        ))}
      </svg>
    </div>
  )
}

export default function ServiceDetailPage() {
  const { id, svc } = useParams<{ id: string; svc: string }>()
  const name = decodeURIComponent(svc)
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [service, setService] = useState<ServiceHealth | null>(null)
  const [incidents, setIncidents] = useState<Incident[]>([])
  const [incErr, setIncErr] = useState<string | null>(null)
  const [trends, setTrends] = useState<ServiceTrends | null>(null)
  const [trendsErr, setTrendsErr] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [updatedAt, setUpdatedAt] = useState(0)
  const lastSeen = useRef(received)

  const load = useCallback(async () => {
    const [s, inc, tr] = await Promise.allSettled([
      api.get<ServiceHealth[]>(`/clusters/${id}/services`),
      api.get<Incident[]>(`/clusters/${id}/incidents`),
      api.get<ServiceTrends>(`/clusters/${id}/services/${encodeURIComponent(name)}/trends`),
    ])
    if (s.status === "fulfilled") {
      setService(s.value.data.find((x) => x.name === name) ?? null)
      setErr(null)
    } else {
      setErr(apiErrorDetail(s.reason, "the API may be unreachable."))
    }
    if (inc.status === "fulfilled") {
      setIncidents(inc.value.data)
      setIncErr(null)
    } else {
      setIncErr(apiErrorDetail(inc.reason, "the API may be unreachable."))
    }
    if (tr.status === "fulfilled") {
      setTrends(tr.value.data)
      setTrendsErr(null)
    } else {
      setTrends(null)
      setTrendsErr(apiErrorDetail(tr.reason, "the API may be unreachable."))
    }
    setUpdatedAt(Date.now())
    setLoading(false)
  }, [id, name])

  useEffect(() => {
    const initial = setTimeout(() => void load(), 0)
    const t = setInterval(load, 12000)
    return () => {
      clearTimeout(initial)
      clearInterval(t)
    }
  }, [load])

  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      const refresh = setTimeout(() => void load(), 0)
      return () => clearTimeout(refresh)
    }
  }, [received, load])

  const freshness = useFreshness(updatedAt)

  const related = incidents.filter((i) => incidentService(i.title) === name.toLowerCase())

  const sig = (k: string, v: string, u: string | null, d: string, alert?: boolean) => (
    <div className={`sx-sig${alert ? " alert" : ""}`}>
      <div className="k">{k}</div>
      <div className="v">
        {v}
        {u && <span className="u">{u}</span>}
      </div>
      <div className="d">{d}</div>
    </div>
  )

  return (
    <ConsolePage
      crumb={
        <>
          <Link href={`/clusters/${id}/services`}>Services</Link> / {name}
        </>
      }
      title={name}
      live={connected}
      updated={freshness}
    >
      <Link href={`/clusters/${id}/services`} className="sx-back">
        ← Services
      </Link>

      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>Couldn’t load metrics for “{name}”: {err}</ErrorNote>
      ) : !service ? (
        <Empty>No Prometheus metrics for “{name}”. It may not be scraped, or has no recent traffic.</Empty>
      ) : (
        <>
          <div className="sx-signals" style={{ gridTemplateColumns: "repeat(4,1fr)", marginTop: 12 }}>
            {sig("Req/s", round(service.rps, 1), null, "1m rate")}
            {sig("Error %", round(service.error_pct, 2), null, "5xx / total · 5m", service.status === "crit")}
            {sig("p95 latency", service.p95_ms === null ? "—" : String(service.p95_ms), service.p95_ms === null ? null : "ms", `p99 ${service.p99_ms ?? "—"}${service.p99_ms === null ? "" : "ms"}`, (service.p95_ms ?? 0) >= 1000)}
            {sig("Status", service.status === "ok" ? "Healthy" : service.status === "warn" ? "Degraded" : "Critical", null, service.workload, service.status === "crit")}
          </div>

          <div className="sx-two" style={{ marginTop: 8 }}>
            <div>
              <SectionTitle title="Incidents" meta="opened by an alert on this service" />
              {incErr && <ErrorNote>Couldn’t load incidents: {incErr}</ErrorNote>}
              {related.length === 0 ? (
                !incErr && <Empty>No alert on this service has opened an incident.</Empty>
              ) : (
                related.map((i) => {
                  const sv = sev(i.severity)
                  const sb = statusBadge(i.status, i.summary)
                  return (
                    <Link key={i.id} href={`/clusters/${id}/incidents/${i.id}`} className="sx-inc">
                      <div className={`sv ${sv.cls}`}>{sv.label}</div>
                      <div className="b2">
                        <div className="t">{i.title}</div>
                        <div className="m">opened {timeAgo(i.created_at)}</div>
                      </div>
                      <div className="clock">
                        <small>{sb.label}</small>
                        {elapsed(i.created_at, i.resolved_at)}
                      </div>
                    </Link>
                  )
                })
              )}
            </div>
            <div>
              <SectionTitle title="Last hour" meta="from Prometheus · a point a minute" />
              {trendsErr ? (
                <ErrorNote>{trendsErr}</ErrorNote>
              ) : (
                trends && (
                  <div className="sx-card">
                    <Trend label="Req/s" unit="" dp={1} series={trends.rps} start={trends.start} step={trends.step_seconds} />
                    <Trend label="Error" unit="%" dp={2} series={trends.error_pct} start={trends.start} step={trends.step_seconds} />
                    <Trend label="p95 latency" unit="ms" dp={0} series={trends.p95_ms} start={trends.start} step={trends.step_seconds} />
                  </div>
                )
              )}
            </div>
          </div>
        </>
      )}
    </ConsolePage>
  )
}
