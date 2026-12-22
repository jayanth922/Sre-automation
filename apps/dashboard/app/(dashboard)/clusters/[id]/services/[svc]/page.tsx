"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { IncidentRow } from "@/components/console/IncidentRow"
import { Chart } from "@/components/console/Chart"
import { type AlertRule, openSpans, watching } from "@/lib/chart"
import {
  type Incident,
  type ServiceBudgets,
  type ServiceHealth,
  type ServiceTrends,
  LEVELS,
  apiErrorDetail,
  budgetHistory,
  incidentName,
  incidentService,
  round,
  serviceBudgetView,
} from "@/lib/console"

const RANGES: [number, string, string][] = [
  [1, "1 hour", "the last hour"],
  [6, "6 hours", "the last 6 hours"],
  [24, "24 hours", "the last 24 hours"],
  [72, "3 days", "the last 3 days"],
]
const SHOWN = 5

const STATE: Record<string, [string, string]> = {
  inactive: ["Quiet", ""],
  pending: ["Condition met, waiting", "warn"],
  firing: ["Firing", "crit"],
}

const held = (s: number) => {
  const [n, unit] = s >= 60 && s % 60 === 0 ? [s / 60, "minute"] : [s, "second"]
  return `${n} ${unit}${n === 1 ? "" : "s"}`
}

function Rules({ rules }: { rules: AlertRule[] }) {
  return (
    <div className="sx-rules">
      {rules.map((r) => {
        const [state, tone] = STATE[r.state ?? ""] ?? ["State unknown", ""]
        return (
          <div key={`${r.name} ${r.query}`} className="rule">
            <div className="top">
              <b>{incidentName(r.name)}</b>
              {r.severity && <span className="sev">{r.severity}</span>}
              <span className={`st ${tone}`}>{state}</span>
            </div>
            <div className="why">{r.for_seconds > 0 ? `Fires once this has been true for ${held(r.for_seconds)}:` : "Fires as soon as this is true:"}</div>
            <code>{r.query}</code>
          </div>
        )
      })}
    </div>
  )
}

export default function ServiceDetailPage() {
  const { id, svc } = useParams<{ id: string; svc: string }>()
  const name = decodeURIComponent(svc)
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [service, setService] = useState<ServiceHealth | null>(null)
  // null until the first successful load, so an unread list never says "none".
  const [incidents, setIncidents] = useState<Incident[] | null>(null)
  const [incErr, setIncErr] = useState<string | null>(null)
  const [hours, setHours] = useState(1)
  // The range each answer is for, so an old range is never labelled as the new one.
  const [history, setHistory] = useState<{ hours: number; trends: ServiceTrends | null; err: string | null } | null>(null)
  const [at, setAt] = useState<number | null>(null)
  const [rules, setRules] = useState<AlertRule[] | null>(null)
  const [rulesErr, setRulesErr] = useState<string | null>(null)
  const [budgets, setBudgets] = useState<ServiceBudgets | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [updatedAt, setUpdatedAt] = useState(0)
  const lastSeen = useRef(received)

  const load = useCallback(async () => {
    const [s, inc] = await Promise.allSettled([
      api.get<ServiceHealth[]>(`/clusters/${id}/services`),
      api.get<Incident[]>(`/clusters/${id}/incidents`),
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

  // A point a minute at most, so the history is read on its own slower beat.
  useEffect(() => {
    let live = true
    const read = () =>
      api.get<ServiceTrends>(`/clusters/${id}/services/${encodeURIComponent(name)}/trends`, { params: { hours } }).then(
        ({ data }) => live && setHistory({ hours, trends: data, err: null }),
        (e) => live && setHistory({ hours, trends: null, err: apiErrorDetail(e, "The API may be unreachable.") }),
      )
    void read()
    const t = setInterval(read, 60000)
    return () => {
      live = false
      clearInterval(t)
    }
  }, [id, name, hours])

  useEffect(() => {
    let live = true
    const read = () => {
      api.get<AlertRule[]>(`/clusters/${id}/alert-rules`).then(
        ({ data }) => {
          if (!live) return
          setRules(data)
          setRulesErr(null)
        },
        (e) => {
          if (!live) return
          setRules(null)
          setRulesErr(apiErrorDetail(e, "The API may be unreachable."))
        },
      )
      api.get<ServiceBudgets>(`/clusters/${id}/budgets`).then(
        ({ data }) => live && setBudgets(data),
        () => live && setBudgets(null),
      )
    }
    read()
    const t = setInterval(read, 60000)
    return () => {
      live = false
      clearInterval(t)
    }
  }, [id, name])

  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      const refresh = setTimeout(() => void load(), 0)
      return () => clearTimeout(refresh)
    }
  }, [received, load])

  const freshness = useFreshness(updatedAt)

  const related = (incidents ?? [])
    .filter((i) => incidentService(i.title) === name.toLowerCase())
    .sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at))
  const open = related.filter((i) => i.status !== "resolved").length
  const current = history?.hours === hours ? history : null
  const trends = current?.trends ?? null
  const period = RANGES.find(([h]) => h === hours)?.[2] ?? ""
  const spans = trends ? openSpans(related, trends.start, trends.end) : []
  const marked = related.filter((i) => spans.some((s) => s.id === i.id))
  const cover = rules && watching(rules, name)
  const budget = budgets?.target_percent != null ? budgets.services.find((b) => b.name === name) : undefined
  const left = budget && serviceBudgetView(budget, budgets?.target_percent ?? 100)
  const tone = (v: number | null, l: { warn: number; crit: number }) =>
    v === null ? undefined : v >= l.crit ? ("alert" as const) : v >= l.warn ? ("warn" as const) : undefined
  const time = (i: number) =>
    trends
      ? new Date((trends.start + i * trends.step_seconds) * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })
      : ""
  const cell = (v: number | null, dp: number, unit = "") => (v === null ? "No reading" : `${round(v, dp)}${unit}`)
  const status = service && { ok: "Healthy", warn: "Degraded", crit: "Critical" }[service.status]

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
              <p className="sx-verdict">
                {trends?.requests != null && trends.failed != null
                  ? trends.failed === 0
                    ? `None of ${trends.requests.toLocaleString()} requests failed in ${period}.`
                    : `${trends.failed.toLocaleString()} of ${trends.requests.toLocaleString()} requests failed in ${period}.`
                  : service.error_pct !== null && `${round(service.error_pct, 2)}% of requests failed in the last 5 minutes.`}
                {service.p99_ms !== null && ` 99 in 100 were answered within ${round(service.p99_ms, 0)} ms over the last 5 minutes.`}
              </p>
            </>
          )}

          <SectionTitle title="How it has been running" meta="from Prometheus; each point averages 5 minutes, and a gap means no reading" />
          <div className="sx-tabs" role="group" aria-label="Time range" style={{ margin: "12px 0 6px" }}>
            {RANGES.map(([h, label]) => (
              <button
                key={h}
                className={h === hours ? "on" : ""}
                aria-pressed={h === hours}
                onClick={() => {
                  setAt(null)
                  setHours(h)
                }}
              >
                {label}
              </button>
            ))}
          </div>
          {!current ? (
            <Spinner />
          ) : current.err || !trends ? (
            <ErrorNote>The history could not be read. {current.err}</ErrorNote>
          ) : (
            <>
              <div className="sx-stack">
                <Chart label="Requests that failed" unit="%" dp={2} series={trends.error_pct} start={trends.start} step={trends.step_seconds}
                  floor={LEVELS.errors.warn} limit={{ at: LEVELS.errors.warn, label: "Degraded from 1%" }} spans={spans} at={at} onAt={setAt}
                  now={{ value: service?.error_pct ?? null, tone: tone(service?.error_pct ?? null, LEVELS.errors) }} />
                <Chart label="p95 response time" unit=" ms" dp={0} series={trends.p95_ms} start={trends.start} step={trends.step_seconds}
                  floor={LEVELS.latency.warn} limit={{ at: LEVELS.latency.warn, label: "Degraded from 500 ms" }} spans={spans} at={at} onAt={setAt}
                  now={{ value: service?.p95_ms ?? null, tone: tone(service?.p95_ms ?? null, LEVELS.latency) }} />
                <Chart label="Requests per second" dp={1} series={trends.rps} start={trends.start} step={trends.step_seconds}
                  spans={spans} at={at} onAt={setAt} now={{ value: service?.rps ?? null }} />
              </div>
              {marked.length > 0 && (
                <p className="sx-marked">
                  <i aria-hidden />
                  <span>
                    Shaded while an incident was open:{" "}
                    {marked.slice(0, 4).map((i, n) => (
                      <span key={i.id}>{n > 0 && ", "}<Link href={`/clusters/${id}/incidents/${i.id}`}>{incidentName(i.title)}</Link></span>
                    ))}
                    {marked.length > 4 && ` and ${marked.length - 4} more`}
                  </span>
                </p>
              )}
              <details className="sx-raw" style={{ marginTop: 12 }}>
                <summary>Show the readings as a table</summary>
                <div className="sx-readings">
                  <table className="sx-tbl">
                    <thead><tr><th className="l">Time</th><th>Failed</th><th>p95</th><th>Requests per second</th></tr></thead>
                    <tbody>
                      {trends.rps.map((_, k) => trends.rps.length - 1 - k).map((i) => (
                        <tr key={i}>
                          <td className="l">{time(i)}</td>
                          <td>{cell(trends.error_pct[i], 2, "%")}</td>
                          <td>{cell(trends.p95_ms[i], 0, " ms")}</td>
                          <td>{cell(trends.rps[i], 1)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
            </>
          )}

          {left && budgets && (
            <>
              <SectionTitle title="Error budget" meta={`${budgets.target_percent}% of requests should succeed over ${budgets.window_days} days`} />
              <div className="sx-bud wide">
                <div className="row">
                  <b>Left to spend</b>
                  <div className="sx-track"><span style={{ width: `${left.remaining ?? 0}%`, background: `var(--${left.tone === "unknown" ? "ink3" : left.tone})` }} /></div>
                  <span className="p" style={{ color: `var(--${left.tone === "unknown" ? "ink3" : left.tone})` }}>{left.left}</span>
                  <small>{left.why}</small>
                </div>
              </div>
              {budgetHistory(budgets) && <p className="sx-help">{budgetHistory(budgets)}</p>}
            </>
          )}

          <SectionTitle title="Alerts that watch it" meta="an incident opens when one of these fires" />
          {rulesErr ? (
            <ErrorNote>The alert rules could not be read. {rulesErr}</ErrorNote>
          ) : (
            cover && (
              <>
                {cover.own.length > 0 ? (
                  <Rules rules={cover.own} />
                ) : (
                  <Empty>
                    No alert names {name}, so requests failing here do not open an incident.
                    {cover.general.length > 0 && " Only the general alerts below could open one."}
                  </Empty>
                )}
                {cover.general.length > 0 && (
                  <details className="sx-raw" style={{ marginTop: 12 }} open={cover.own.length === 0}>
                    <summary>{cover.general.length} general alert{cover.general.length === 1 ? "" : "s"}, not tied to one service</summary>
                    <Rules rules={cover.general} />
                  </details>
                )}
              </>
            )
          )}

          <SectionTitle title="Incidents on this service" meta={incErr || !incidents ? undefined : `${related.length} so far, ${open} open`} />
          {incErr && <ErrorNote>Incidents could not be loaded. {incErr}</ErrorNote>}
          {related.length === 0 ? (
            !incErr && incidents && <Empty>No alert on this service has opened an incident.</Empty>
          ) : (
            <>
              <div className="sx-list">
                {related.slice(0, SHOWN).map((i) => <IncidentRow key={i.id} inc={i} clusterId={id} showService={false} />)}
              </div>
              {related.length > SHOWN && (
                <details className="sx-raw" style={{ marginTop: 12 }}>
                  <summary>Show {related.length - SHOWN} older</summary>
                  <div className="sx-list">
                    {related.slice(SHOWN).map((i) => <IncidentRow key={i.id} inc={i} clusterId={id} showService={false} />)}
                  </div>
                </details>
              )}
            </>
          )}
        </>
      )}
    </ConsolePage>
  )
}
