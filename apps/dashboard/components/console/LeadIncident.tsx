"use client"

import { useEffect, useState } from "react"
import Link from "next/link"
import { api } from "@/lib/auth-context"
import { Account } from "@/components/console/Account"
import { type Incident, type Transcript, incidentName, timeAgo } from "@/lib/console"
import { accountSentence, accountSpans, codeFix, fixPhase, phaseBadge, totalText } from "@/lib/account"
import { type ApprovalRecord, isMissing, reportSource, timelineReports } from "@/lib/why"

/** The incident that matters most right now, told as an account. Its sentence
 *  needs only the list row; the bar fills in when the timeline has loaded. */
export function LeadIncident({ inc, clusterId, nowMs }: { inc: Incident; clusterId: string; nowMs: number }) {
  const [data, setData] = useState<{ id: string; tx: Transcript; approvals: ApprovalRecord[] | null } | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let live = true
    Promise.allSettled([
      api.get<Transcript>(`/incidents/${inc.id}/transcript`),
      api.get<ApprovalRecord[]>(`/incidents/${inc.id}/approvals`),
    ]).then(([t, a]) => {
      if (!live) return
      setFailed(t.status === "rejected")
      if (t.status === "fulfilled") {
        setData({ id: inc.id, tx: t.value.data, approvals: a.status === "fulfilled" ? a.value.data : null })
      }
    })
    return () => {
      live = false
    }
    // Reload with the list, so an open incident's bar keeps up.
  }, [inc.id, inc.status, nowMs])

  const mine = data?.id === inc.id ? data : null
  const source = mine ? reportSource(null, null, timelineReports(mine.tx.events)) : null
  const report = source && !isMissing(source) ? source.value.report : null
  const phase = mine ? fixPhase(inc.status, null, mine.tx.events, mine.approvals, mine.tx.investigation_stopped) : null
  const fix = mine ? codeFix(mine.tx.events) : null
  const sb = phaseBadge(inc, phase, fix)
  // Until the timeline is in, saying "no change was made" would be a guess.
  const sentence = mine ? accountSentence(inc, report, phase, fix) : `${incidentName(inc.title)}. ${sb.label}.`
  return (
    <Account
      sentence={<Link href={`/clusters/${clusterId}/incidents/${inc.id}`}>{sentence}</Link>}
      context={
        <>
          <span className={`sx-badge ${sb.cls}`}>{sb.label}</span>
          <span>{incidentName(inc.title)}</span>
          <span>Opened {timeAgo(inc.created_at)}</span>
          <span>{totalText(inc, nowMs)}</span>
          {failed && <span style={{ color: "var(--crit)" }}>Its timeline could not be loaded</span>}
        </>
      }
      spans={mine ? accountSpans(inc, mine.tx.events, mine.approvals, nowMs) : []}
    />
  )
}
