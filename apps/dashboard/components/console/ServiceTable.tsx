import Link from "next/link"
import { useRouter } from "next/navigation"
import { Pager, usePaged } from "@/components/console/ui"
import { type AlertRule, niceTop, watching } from "@/lib/chart"
import { LEVELS, type Incident, type ServiceHealth, errCls, incidentName, incidentService, round, serviceBadge, timeAgo, trendLines } from "@/lib/console"

const NO_READING = <span style={{ color: "var(--ink3)" }}>No reading</span>

/** Health of each service. `trends` and `latest` add columns where the page
 *  wants them, and `incidents` also keeps a service with one open from reading
 *  as healthy; a service whose trend could not be read says so. Every trend is
 *  drawn on a scale of at least 1%, so a stray failure looks as small as it is. */
export function ServiceTable({ services, clusterId, trends, incidents, latest = false, rules }: {
  services: ServiceHealth[]
  clusterId: string
  trends?: Record<string, (number | null)[] | null>
  incidents?: Incident[] | null
  latest?: boolean
  rules?: AlertRule[] | null
}) {
  const router = useRouter()
  const paged = usePaged(services)
  return (
    <>
    <div className="sx-tblwrap">
      <table className="sx-tbl">
        <thead>
          <tr>
            <th className="l">Service</th>
            <th className="l">Status</th>
            <th>Requests per second</th>
            <th>Failed</th>
            {trends && <th className="l">Failures, last hour</th>}
            <th>p95</th>
            <th>p99</th>
            {latest && <th className="l">Latest incident</th>}
          </tr>
        </thead>
        <tbody>
          {paged.rows.map((s) => {
            const href = `/clusters/${clusterId}/services/${encodeURIComponent(s.name)}`
            const last = incidents
              ?.filter((i) => incidentService(i.title) === s.name.toLowerCase())
              .sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at))[0]
            const series = trends?.[s.name]
            const peak = Math.max(0, ...(series ?? []).filter((v) => v !== null))
            const badge = serviceBadge(s, incidents)
            const t = series ? trendLines(series, 110, 24, niceTop(peak, LEVELS.errors.warn)) : null
            return (
              <tr key={s.name} className="click" onClick={() => router.push(href)}>
                <td className="l">
                  <span className="sx-svcn">
                    <Link href={href} onClick={(e) => e.stopPropagation()}>{s.name}</Link>
                    {s.workload && s.workload !== s.name && <small>{s.workload}</small>}
                  </span>
                </td>
                <td className="l"><span className={`sx-badge ${badge.cls}`}>{badge.label}</span></td>
                <td>{s.rps === null ? NO_READING : round(s.rps, 1)}</td>
                <td className={errCls(s.error_pct)}>{s.error_pct === null ? NO_READING : `${round(s.error_pct, 2)}%`}</td>
                {trends && (
                  <td className="l">
                    {series === undefined ? null : t && t.peak !== null ? (
                      <span className="sx-row" style={{ flexWrap: "nowrap" }}>
                        <svg width="110" height="24" viewBox="0 0 110 24" role="img" aria-label={`Failed requests in the last hour, peak ${round(t.peak, 2)}%, drawn on a scale of ${niceTop(peak, LEVELS.errors.warn)}%`}>
                          {t.lines.map((p, i) => <polyline key={i} fill="none" stroke={peak >= LEVELS.errors.crit ? "var(--crit)" : peak >= LEVELS.errors.warn ? "var(--warn)" : "var(--ink3)"} strokeWidth="1.5" strokeLinejoin="round" points={p} />)}
                        </svg>
                        <span style={{ color: "var(--ink3)", fontSize: 13, whiteSpace: "nowrap" }}>{t.peak === 0 ? "none" : `peak ${round(t.peak, 2)}%`}</span>
                      </span>
                    ) : NO_READING}
                  </td>
                )}
                <td className={(s.p95_ms ?? 0) >= 1000 ? "bad" : ""}>{s.p95_ms === null ? NO_READING : `${s.p95_ms} ms`}</td>
                <td>{s.p99_ms === null ? NO_READING : `${s.p99_ms} ms`}</td>
                {latest && (
                  <td className="l">
                    {incidents === null ? <span style={{ color: "var(--ink3)" }}>Could not load</span> : last ? (
                      <>
                        <Link href={`/clusters/${clusterId}/incidents/${last.id}`} className="sx-link" onClick={(e) => e.stopPropagation()}>{incidentName(last.title)}</Link>
                        <div style={{ fontSize: 13, color: "var(--ink3)" }}>{last.resolved_at ? timeAgo(last.created_at) : "Open now"}</div>
                      </>
                    ) : (
                      <span style={{ color: "var(--ink3)" }}>
                        None
                        {rules && watching(rules, s.name).own.length === 0 && <small style={{ display: "block", fontSize: 13 }}>No alert of its own</small>}
                      </span>
                    )}
                  </td>
                )}
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
    <Pager {...paged} what="services" />
    </>
  )
}
