"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { IncidentRow } from "@/components/console/IncidentRow"
import { type ServiceHealth, type ServiceTrends, type Incident, apiErrorDetail, incidentService, round, trendLines } from "@/lib/console"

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
  const { lines, peak } = trendLines(series, 300, 64)
  const latest = series.findLast((v) => v !== null) ?? null
  const summary = peak === null ? "No readings" : `${round(latest, dp)}${unit} now, ${round(peak, dp)}${unit} at its peak`
  const pointed = at === null ? null : series[at]
  const readout =
    at === null
      ? summary
      : `${new Date((start + at * step) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}: ${
          pointed === null ? "no reading" : `${round(pointed, dp)}${unit}`
        }`
  const x = at === null ? 0 : (at / Math.max(1, series.length - 1)) * 300
  return (
    <div style={{ padding: "14px 0" }}>
      <div className="sx-kv" style={{ padding: 0, border: "none" }}>
        <span className="k">{label}</span>
        <span className="v">{readout}</span>
      </div>
      <svg
        role="img"
        aria-label={`${label}, last hour: ${summary}`}
        viewBox="0 0 300 64"
        preserveAspectRatio="none"
        style={{ display: "block", width: "100%", height: 64, marginTop: 6, borderBottom: "1px solid var(--rule)" }}
        onPointerMove={(e) => {
          const box = e.currentTarget.getBoundingClientRect()
          const i = Math.round(((e.clientX - box.left) / box.width) * (series.length - 1))
          setAt(Math.min(series.length - 1, Math.max(0, i)))
        }}
        onPointerLeave={() => setAt(null)}
      >
        <rect width="300" height="64" fill="transparent" />
        {at !== null && <line x1={x} x2={x} y1="0" y2="64" stroke="var(--rule2)" vectorEffect="non-scaling-stroke" />}
        {lines.map((points, i) => (
          <polyline key={i} fill="none" stroke="var(--ink2)" strokeWidth="2" vectorEffect="non-scaling-stroke" points={points} />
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
      setErr(apiErrorDetail(s.reason, "The API may be unreachable."))
    }
    if (inc.status === "fulfilled") {
      setIncidents(inc.value.data)
      setIncErr(null)
    } else {
      setIncErr(apiErrorDetail(inc.reason, "The API may be unreachable."))
    }
    if (tr.status === "fulfilled") {
      setTrends(tr.value.data)
      setTrendsErr(null)
    } else {
      setTrends(null)
      setTrendsErr(apiErrorDetail(tr.reason, "The API may be unreachable."))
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

  const open = related.filter((i) => i.status !== "resolved").length
  const status = service && { ok: "Healthy", warn: "Degraded", crit: "Critical" }[service.status]
  const fact = (k: string, v: number | null, unit: string, dp: number, tone?: string) => (
    <div className={`sx-sig${tone ? ` ${tone}` : ""}`}>
      <div className="k">{k}</div>
      <div className="v">
        {v === null ? "—" : round(v, dp)}
        {v !== null && unit && <span className="u">{unit}</span>}
      </div>
      {v === null && <div className="d">No reading</div>}
    </div>
  )

  return (
    <ConsolePage
      crumb={<Link href={`/clusters/${id}/services`}>Services</Link>}
      title={name}
      live={connected}
      updated={freshness}
    >
      {loading ? (
        <Spinner />
      ) : (
        <>
          {err ? (
            <ErrorNote>The health of {name} could not be read. {err}</ErrorNote>
          ) : !service ? (
            <Empty>Prometheus has no recent metrics for {name}. It may not be scraped, or it has had no traffic.</Empty>
          ) : (
            <>
              <div className="sx-row" style={{ marginTop: 14 }}>
                <span className={`sx-badge ${service.status}`}>{status}</span>
                {service.workload && service.workload !== name && <span className="sx-help" style={{ margin: 0 }}>Runs as {service.workload}</span>}
              </div>
              <div className="sx-signals">
                {fact("Requests per second", service.rps, "", 1)}
                {fact("Requests that failed", service.error_pct, "%", 2, (service.error_pct ?? 0) >= 5 ? "alert" : (service.error_pct ?? 0) >= 1 ? "warn" : undefined)}
                {fact("p95 response time", service.p95_ms, "ms", 0, (service.p95_ms ?? 0) >= 1000 ? "alert" : undefined)}
                {fact("p99 response time", service.p99_ms, "ms", 0)}
              </div>
            </>
          )}

          <SectionTitle title="Last hour" meta="one reading a minute from Prometheus; a gap means no reading" />
          {trendsErr ? (
            <ErrorNote>The last hour could not be read. {trendsErr}</ErrorNote>
          ) : (
            trends && (
              <div className="sx-trends">
                <Trend label="Requests per second" unit="" dp={1} series={trends.rps} start={trends.start} step={trends.step_seconds} />
                <Trend label="Requests that failed" unit="%" dp={2} series={trends.error_pct} start={trends.start} step={trends.step_seconds} />
                <Trend label="p95 response time" unit="ms" dp={0} series={trends.p95_ms} start={trends.start} step={trends.step_seconds} />
              </div>
            )
          )}

          <SectionTitle title="Incidents on this service" meta={incErr ? undefined : `${related.length} so far, ${open} open`} />
          {incErr && <ErrorNote>Incidents could not be loaded. {incErr}</ErrorNote>}
          {related.length === 0 ? (
            !incErr && <Empty>No alert on this service has opened an incident.</Empty>
          ) : (
            <div className="sx-list">
              {related
                .slice()
                .sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at))
                .map((i) => <IncidentRow key={i.id} inc={i} clusterId={id} showService={false} />)}
            </div>
          )}
        </>
      )}
    </ConsolePage>
  )
}
