"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { cap, fmtDateTimeUTC, fmtSpan, runSubject, timeAgo } from "@/lib/console"

interface RunManifest {
  id: string
  job_id: string
  incident_id: string
  schema_version: number
  manifest: Record<string, unknown>
  manifest_sha256: string
  comparable: boolean
  non_comparable_reasons: string[]
  root_trace_id: string
  created_at: string
}

interface Job {
  id: string
  cluster_id: string
  job_type: string
  status: string
  payload: string | null
  result: string | null
  logs: string | null
  created_at: string
  started_at: string | null
  completed_at: string | null
  run_manifest: RunManifest | null
  incident_id: string | null
  idempotency_key: string | null
  attempt_count: number | null
  max_attempts: number | null
  lease_owner: string | null
  lease_expires_at: string | null
  cancel_requested_at: string | null
  last_error: string | null
}

/** One flattened field the two manifests disagree about. */
interface Difference {
  path: string
  left: unknown
  right: unknown
}

interface Comparison {
  left_job_id: string
  right_job_id: string
  comparable: boolean
  non_comparable_reasons: string[]
  configuration_equal: boolean
  configuration_differences: Difference[]
  input_differences: Difference[]
}

// A job in one of these is still moving, so the list keeps polling. A list of
// finished jobs is static and polling it is pure noise.
const ACTIVE = new Set(["pending", "running"])

const STATUS_TONE: Record<string, string> = {
  completed: "ok",
  running: "sel",
  pending: "neutral",
  degraded: "warn",
  failed: "crit",
  dead_letter: "crit",
  cancelled: "neutral",
}

const short = (id: string) => id.slice(0, 8)
const words = (s: string) => s.replace(/_/g, " ")

function scalar(v: unknown): string {
  if (v === null || v === undefined) return "—"
  return typeof v === "string" ? v : JSON.stringify(v)
}

function detail(e: unknown, fallback: string): string {
  const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof d === "string" ? d : fallback
}

function DiffTable({ title, rows }: { title: string; rows: Difference[] }) {
  if (rows.length === 0) return null
  return (
    <>
      <h4 style={{ margin: "18px 0 0", fontSize: 14.5, fontWeight: 650 }}>{title}</h4>
      <div className="sx-tblwrap">
        <table className="sx-tbl">
          <thead>
            <tr>
              <th className="l">Field</th>
              <th className="l">This run</th>
              <th className="l">The other run</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((d) => (
              <tr key={d.path}>
                <td className="l sx-mono">{d.path}</td>
                <td className="l" style={{ overflowWrap: "anywhere" }}>{scalar(d.left)}</td>
                <td className="l" style={{ overflowWrap: "anywhere" }}>{scalar(d.right)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  )
}

const differ = (n: number, what: string) => (n === 1 ? `1 ${what} differs` : `${n} ${what}s differ`)

const took = (j: Job): string | null =>
  j.started_at && j.completed_at ? fmtSpan(new Date(j.completed_at).getTime() - new Date(j.started_at).getTime()) : null

export default function JobsPage() {
  const { id } = useParams<{ id: string }>()
  // Jobs are created by the alert pipeline, so an incident lifecycle event is a
  // reliable cue that the list has changed.
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [jobs, setJobs] = useState<Job[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState(false)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  const lastSeen = useRef(received)
  const [selected, setSelected] = useState<string | null>(null)
  const [cancelling, setCancelling] = useState<string | null>(null)
  const [actionErr, setActionErr] = useState<string | null>(null)
  const [against, setAgainst] = useState("")
  const [comparison, setComparison] = useState<Comparison | null>(null)
  const [comparing, setComparing] = useState(false)
  // `?job=<id>` (the incident page's run strip) opens that job, with its
  // manifest and compare control. Read once on mount, from the URL.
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

  const active = jobs.some((j) => ACTIVE.has(j.status))
  // Said "one still running" for any number of jobs, queued ones included.
  const queued = jobs.filter((j) => j.status === "pending").length
  const running = jobs.filter((j) => j.status === "running").length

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
  const job = jobs.find((j) => j.id === selected) ?? null
  const others = jobs.filter((j) => j.run_manifest && j.id !== selected)
  const linkedMissing = !loading && !err && linked !== null && !jobs.some((j) => j.id === linked)

  // A deep link opens its run and scrolls to it once.
  const linkedFound = linked !== null && job?.id === linked
  const scrolled = useRef(false)
  useEffect(() => {
    if (linkedFound && !scrolled.current) {
      scrolled.current = true
      detailRef.current?.scrollIntoView({ block: "start" })
    }
  }, [linkedFound])

  const select = (jobId: string) => {
    setSelected(jobId === selected ? null : jobId)
    setComparison(null)
    setAgainst("")
    setActionErr(null)
  }

  const cancel = async (jobId: string) => {
    setCancelling(jobId)
    setActionErr(null)
    try {
      await api.post(`/clusters/${id}/jobs/${jobId}/cancel`)
    } catch (e) {
      // A 409 usually means the worker finished it first; the refresh below
      // shows what actually happened either way.
      setActionErr(detail(e, "The run could not be asked to stop."))
    } finally {
      setCancelling(null)
      load()
    }
  }

  const compare = async () => {
    if (!job || !against) return
    setComparing(true)
    setActionErr(null)
    try {
      const { data } = await api.get<Comparison>(`/clusters/${id}/jobs/${job.id}/manifest/compare/${against}`)
      setComparison(data)
    } catch (e) {
      setActionErr(detail(e, "These two runs could not be compared."))
      setComparison(null)
    } finally {
      setComparing(false)
    }
  }

  const detailOf = (job: Job) => (
    <div ref={detailRef} style={{ gridColumn: "1 / -1", scrollMarginTop: 110, marginTop: 12, paddingTop: 6, borderTop: "1px solid var(--rule)" }} id={`run-${job.id}`}>
      {job.last_error && (
        <div className="sx-note crit">
          <b>Last error.</b> {job.last_error}
        </div>
      )}
      <div style={{ maxWidth: 640 }}>
        <div className="sx-kv"><span className="k">Queued</span><span className="v">{fmtDateTimeUTC(job.created_at)} UTC</span></div>
        {job.started_at && <div className="sx-kv"><span className="k">Started</span><span className="v">{fmtDateTimeUTC(job.started_at)} UTC</span></div>}
        {job.completed_at && <div className="sx-kv"><span className="k">Finished</span><span className="v">{fmtDateTimeUTC(job.completed_at)} UTC</span></div>}
        <div className="sx-kv"><span className="k">Attempts used</span><span className="v">{job.attempt_count ?? 0} of {job.max_attempts ?? 1}</span></div>
      </div>

      {job.run_manifest ? (
        <>
          <p className="sx-help" style={{ marginTop: 14 }}>
            {job.run_manifest.comparable
              ? "The run recorded its model, prompts, tools and settings, so it can be compared with another run."
              : `This run cannot be fairly compared with another${job.run_manifest.non_comparable_reasons.length ? `: ${job.run_manifest.non_comparable_reasons.join("; ")}` : ""}.`}
          </p>
          {others.length > 0 && (
            <div className="sx-row" style={{ marginTop: 10, maxWidth: 640, flexWrap: "nowrap" }}>
              <select className="sx-input" value={against} onChange={(e) => setAgainst(e.target.value)} aria-label="Run to compare with">
                <option value="">Choose a run to compare with</option>
                {others.map((o) => (
                  <option key={o.id} value={o.id}>{runSubject(o).name}, {fmtDateTimeUTC(o.created_at)} UTC</option>
                ))}
              </select>
              <button className="sx-btn" onClick={compare} disabled={!against || comparing}>
                {comparing ? "Comparing" : "Compare"}
              </button>
            </div>
          )}
        </>
      ) : (
        <div className="sx-note">This run left no record of its settings, so it cannot be compared with another run.</div>
      )}

      {actionErr && <ErrorNote>{actionErr}</ErrorNote>}

      {comparison && (
        <div style={{ marginTop: 20 }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 650 }}>
            {comparison.configuration_equal && comparison.input_differences.length === 0
              ? "Both runs had the same settings and the same input"
              : `${comparison.configuration_equal ? "Same settings" : differ(comparison.configuration_differences.length, "setting")}, ${
                  comparison.input_differences.length === 0 ? "same input" : differ(comparison.input_differences.length, "input")
                }`}
          </h3>
          {!comparison.comparable && (
            <div className="sx-note warn">
              These runs were not made under the same conditions
              {comparison.non_comparable_reasons.length > 0 ? ` (${comparison.non_comparable_reasons.join("; ")})` : ""}. The
              differences below are exact, but they do not explain a different outcome on their own.
            </div>
          )}
          <DiffTable title="Settings that differ" rows={comparison.configuration_differences} />
          <DiffTable title="Inputs that differ" rows={comparison.input_differences} />
        </div>
      )}

      {ACTIVE.has(job.status) && (
        <div className="sx-btnrow" style={{ alignItems: "center" }}>
          <button className="sx-btn danger" onClick={() => cancel(job.id)} disabled={cancelling === job.id || !!job.cancel_requested_at}>
            {job.cancel_requested_at ? "Stop requested" : cancelling === job.id ? "Asking it to stop" : "Stop this run"}
          </button>
          <span className="sx-help" style={{ margin: 0 }}>
            {job.cancel_requested_at
              ? `Asked ${timeAgo(job.cancel_requested_at)}. It stops at its next checkpoint, not mid-step.`
              : "It stops at its next checkpoint, not mid-step."}
          </span>
        </div>
      )}

      <details className="sx-raw" style={{ marginTop: 14 }}>
        <summary>Technical details</summary>
        <div style={{ maxWidth: 640 }}>
          <div className="sx-kv"><span className="k">Run ID</span><span className="v sx-mono">{job.id}</span></div>
          {job.lease_owner && <div className="sx-kv"><span className="k">Held by worker</span><span className="v sx-mono">{job.lease_owner}</span></div>}
          {job.lease_expires_at && <div className="sx-kv"><span className="k">Hold ends</span><span className="v">{fmtDateTimeUTC(job.lease_expires_at)} UTC</span></div>}
          {job.idempotency_key && <div className="sx-kv"><span className="k">Duplicate-check key</span><span className="v sx-mono">{job.idempotency_key}</span></div>}
          {job.run_manifest && (
            <>
              <div className="sx-kv"><span className="k">Manifest hash</span><span className="v sx-mono">{job.run_manifest.manifest_sha256.slice(0, 16)}</span></div>
              <div className="sx-kv"><span className="k">Manifest version</span><span className="v">{job.run_manifest.schema_version}</span></div>
              {job.run_manifest.root_trace_id && <div className="sx-kv"><span className="k">Trace ID</span><span className="v sx-mono">{job.run_manifest.root_trace_id}</span></div>}
            </>
          )}
        </div>
        {job.logs && <div className="sx-logbox">{job.logs}</div>}
      </details>
    </div>
  )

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
          <p className="sx-lede">
            Each alert starts one run of the agent. Open a run to see how it finished, or compare its settings with another.
          </p>
          <SectionTitle
            title={`${jobs.length} run${jobs.length === 1 ? "" : "s"}`}
            meta={running || queued ? [running ? `${running} running` : "", queued ? `${queued} queued` : ""].filter(Boolean).join(", ") : undefined}
          />
          {linkedMissing && (
            <ErrorNote>
              The linked run {short(linked as string)} is not in this cluster&apos;s job list.
            </ErrorNote>
          )}
          <div className="sx-list">
            {jobs.map((j) => {
              const { name, service } = runSubject(j)
              const open = j.id === selected
              const length = took(j)
              return (
                <div key={j.id} className="sx-rec">
                  <div style={{ minWidth: 0 }}>
                    <b>{name}</b>
                    <div className="m">
                      {service ? `On ${service}. ` : ""}
                      {length ? `Ran for ${length}` : j.started_at ? `Started ${timeAgo(j.started_at)}` : "Not started yet"}
                      {(j.attempt_count ?? 0) > 1 ? `, on attempt ${j.attempt_count} of ${j.max_attempts ?? 1}` : ""}
                    </div>
                    <div className="acts">
                      <button className="sx-link" aria-expanded={open} aria-controls={`run-${j.id}`} onClick={() => select(j.id)}>
                        {open ? "Hide the run" : "Open the run"}
                      </button>
                      {j.incident_id && <Link className="sx-link" href={`/clusters/${id}/incidents/${j.incident_id}`}>See the incident</Link>}
                    </div>
                  </div>
                  <div className="when">
                    <span className={`sx-badge ${STATUS_TONE[j.status] ?? "neutral"}`}>
                      {j.cancel_requested_at && ACTIVE.has(j.status) ? "Stopping" : cap(words(j.status))}
                    </span>
                    <span>{fmtDateTimeUTC(j.started_at ?? j.created_at)} UTC</span>
                  </div>
                  {open && detailOf(j)}
                </div>
              )
            })}
          </div>
        </>
      )}
    </ConsolePage>
  )
}
