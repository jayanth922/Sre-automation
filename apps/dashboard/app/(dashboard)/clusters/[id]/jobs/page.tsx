"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { type Job, RunCompare, RunDetail, investigated } from "@/components/console/RunDetail"
import { Spinner, Empty, ErrorNote, Pager, useFreshness, usePaged } from "@/components/console/ui"
import { apiErrorDetail, fmtDateTimeUTC, runSubject, timeAgo } from "@/lib/console"
import { PAGE_SIZE } from "@/lib/paging"
import { type Group, runBadge, runSentence, unsettled } from "@/lib/runs"

// Only these can still be stopped: the process is queued or working.
const STOPPABLE = new Set(["pending", "running"])

const GROUPS: [Group | "all", string][] = [
  ["all", "All"],
  ["active", "In progress"],
  ["pending", "Pending approval"],
  ["completed", "Completed"],
  ["cancelled", "Cancelled"],
  ["other", "Ended without a fix"],
]

const MEANING: Record<Group | "all", string> = {
  all: "Each alert starts one run of the agent. A run is completed once its approved fix has been carried out, whether or not it worked.",
  active: "The agent is investigating, or is applying a fix someone approved.",
  pending: "The agent has a fix ready. Nothing runs until someone replies “approve fix” in Slack, and “cancel fix” turns it down.",
  completed: "Someone approved the fix and the agent acted on it. The label says so when the fix did not work.",
  cancelled: "The on-call person replied “cancel fix” in Slack, so nothing was changed.",
  other: "No fix was carried out: the agent handed over to a person, was stopped early, or nobody answered in time.",
}

export default function JobsPage() {
  const { id } = useParams<{ id: string }>()
  const { isAdmin } = useAuth()
  // Jobs are created by the alert pipeline, so an incident lifecycle event is a
  // reliable cue that the list has changed.
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [jobs, setJobs] = useState<Job[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState(false)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  const lastSeen = useRef(received)
  const [group, setGroup] = useState<Group | "all">("all")
  const [selected, setSelected] = useState<string | null>(null)
  const [cancelling, setCancelling] = useState<string | null>(null)
  const [actionErr, setActionErr] = useState<string | null>(null)
  // `?job=<id>` (the incident page's run strip) opens that run. Read once on
  // mount, from the URL.
  const [linked, setLinked] = useState<string | null>(null)
  const detailRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const jobId = new URLSearchParams(window.location.search).get("job")
    if (jobId) {
      setLinked(jobId)
      setSelected(jobId)
    }
  }, [])

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<Job[]>(`/clusters/${id}/jobs`)
      setJobs(data)
      setErr(false)
      setUpdatedAt(Date.now())
    } catch {
      setErr(true)
    } finally {
      setLoading(false)
    }
  }, [id])

  useEffect(() => {
    load()
  }, [load])

  // Polls while a run can still change; a settled list is static.
  const active = jobs.some(unsettled)
  useEffect(() => {
    if (!active) return
    const t = setInterval(load, 10000)
    return () => clearInterval(t)
  }, [active, load])

  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      load()
    }
  }, [received, load])

  const freshness = useFreshness(updatedAt)
  const count = (g: Group | "all") => (g === "all" ? jobs.length : jobs.filter((j) => runBadge(j).group === g).length)
  const inGroup = group === "all" ? jobs : jobs.filter((j) => runBadge(j).group === group)
  const paged = usePaged(inGroup, group)
  const linkedAt = linked === null ? -1 : jobs.findIndex((j) => j.id === linked)

  // A deep link turns to the page its run is on, then scrolls to it, once.
  const turned = useRef(false)
  const scrolled = useRef(false)
  const { go } = paged
  useEffect(() => {
    if (linkedAt >= 0 && !turned.current) {
      turned.current = true
      go(Math.floor(linkedAt / PAGE_SIZE) + 1)
    }
  }, [linkedAt, go])
  useEffect(() => {
    if (turned.current && !scrolled.current && detailRef.current && selected === linked) {
      scrolled.current = true
      detailRef.current.scrollIntoView({ block: "start" })
    }
  })

  const cancel = async (jobId: string) => {
    setCancelling(jobId)
    setActionErr(null)
    try {
      await api.post(`/clusters/${id}/jobs/${jobId}/cancel`)
    } catch (e) {
      // A 409 usually means the worker finished it first; the refresh below
      // shows what actually happened either way.
      setActionErr(apiErrorDetail(e, "The run could not be asked to stop."))
    } finally {
      setCancelling(null)
      load()
    }
  }

  const row = (j: Job) => {
    const { name, service } = runSubject(j)
    const badge = runBadge(j)
    const open = j.id === selected
    const length = investigated(j)
    const stoppable = STOPPABLE.has(j.status)
    return (
      <div key={j.id} className="sx-rec">
        <div style={{ minWidth: 0 }}>
          <b>{name}</b>
          <div className="m">{runSentence(j)}</div>
          <div className="m" style={{ color: "var(--ink3)" }}>
            {service ? `On ${service}. ` : ""}
            {length ? `Investigated for ${length}` : j.started_at && unsettled(j) ? `Started ${timeAgo(j.started_at)}` : "Never started"}
            {(j.attempt_count ?? 0) > 1 ? `, on attempt ${j.attempt_count}` : ""}
          </div>
          <div className="acts">
            <button className="sx-link" aria-expanded={open} aria-controls={`run-${j.id}`} onClick={() => { setSelected(open ? null : j.id); setActionErr(null) }}>
              {open ? "Hide the run" : "Open the run"}
            </button>
            {j.incident_id && <Link className="sx-link" href={`/clusters/${id}/incidents/${j.incident_id}`}>See the incident</Link>}
          </div>
        </div>
        <div className="when">
          <span className={`sx-badge ${badge.cls}`}>{j.cancel_requested_at && stoppable ? "Stopping" : badge.label}</span>
          <span>{fmtDateTimeUTC(j.started_at ?? j.created_at)} UTC</span>
        </div>
        {open && (
          <div ref={detailRef} className="sx-run" id={`run-${j.id}`}>
            {stoppable && isAdmin && (
              <div className="sx-btnrow" style={{ alignItems: "center" }}>
                <button className="sx-btn danger" onClick={() => cancel(j.id)} disabled={cancelling === j.id || !!j.cancel_requested_at}>
                  {j.cancel_requested_at ? "Stop requested" : cancelling === j.id ? "Asking it to stop" : "Stop this run"}
                </button>
                <span className="sx-help" style={{ margin: 0 }}>
                  {j.cancel_requested_at ? `Asked ${timeAgo(j.cancel_requested_at)}. ` : ""}It stops at its next checkpoint, not mid-step.
                </span>
              </div>
            )}
            {actionErr && <ErrorNote>{actionErr}</ErrorNote>}
            <RunDetail job={j} />
            {!stoppable && <RunCompare job={j} others={jobs.filter((o) => o.run_manifest && o.id !== j.id)} clusterId={id} />}
          </div>
        )}
      </div>
    )
  }

  return (
    <ConsolePage title="Agent runs" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>Agent runs could not be loaded. The API may be unreachable; reload the page to try again.</ErrorNote>
      ) : jobs.length === 0 ? (
        <Empty>There are no agent runs yet. One starts each time an alert opens an incident.</Empty>
      ) : (
        <>
          <div className="sx-tabs">
            {GROUPS.map(([g, label]) => (
              <button key={g} className={group === g ? "on" : ""} aria-pressed={group === g} onClick={() => setGroup(g)}>
                {label}<span className="n">{count(g)}</span>
              </button>
            ))}
          </div>
          <p className="sx-lede">{MEANING[group]}</p>
          {linked !== null && linkedAt < 0 && <ErrorNote>The linked run {linked.slice(0, 8)} is not one of this cluster&apos;s runs.</ErrorNote>}
          {inGroup.length === 0 ? <Empty>No run is in this state.</Empty> : <div className="sx-list">{paged.rows.map(row)}</div>}
          <Pager {...paged} what="runs" />
        </>
      )}
    </ConsolePage>
  )
}
