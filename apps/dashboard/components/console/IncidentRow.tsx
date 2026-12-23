import Link from "next/link"
import { type Incident, fmtDateTimeUTC, fmtSpan, incidentName, incidentService, sev, statusBadge, timeAgo } from "@/lib/console"
import { oneLine } from "@/lib/plain"

/** One incident in a list: what it was and what came of it, in one plain line. */
export function IncidentRow({ inc, clusterId, showService = true }: { inc: Incident; clusterId: string; showService?: boolean }) {
  const sv = sev(inc.severity)
  const sb = statusBadge(inc.status, inc.summary)
  const service = showService ? incidentService(inc.title) : null
  const opened = new Date(inc.created_at).getTime()
  return (
    <Link href={`/clusters/${clusterId}/incidents/${inc.id}`} className="sx-inc">
      <div className="t">{incidentName(inc.title)}</div>
      <div className="m">{oneLine(inc)}</div>
      <div className="f">
        <span className={`sv ${sv.cls}`}>{sv.label}</span>
        {service && <span>{service}</span>}
        <span title={fmtDateTimeUTC(inc.created_at)}>Opened {timeAgo(inc.created_at)}</span>
      </div>
      <div className="clock">
        <span className={`sx-badge ${sb.cls}`}>{sb.label}</span>
        <span>{inc.resolved_at ? `Took ${fmtSpan(new Date(inc.resolved_at).getTime() - opened)}` : "Still open"}</span>
      </div>
    </Link>
  )
}
