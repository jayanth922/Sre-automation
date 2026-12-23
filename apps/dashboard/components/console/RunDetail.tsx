"use client"

import { useState, type ReactNode } from "react"
import Link from "next/link"
import { api } from "@/lib/auth-context"
import { type LangfuseRun } from "@/components/console/Evidence"
import { ErrorNote } from "@/components/console/ui"
import { apiErrorDetail, fmtDateTimeUTC, fmtSpan, fmtTimeUTC, runSubject } from "@/lib/console"
import {
  type Difference, type Effort, type Run, causeLine, langfuseEffort, ownEffort, rawError, runBadge, runSentence, runSteps, runStory, settingChanges,
} from "@/lib/runs"

export interface Job extends Run {
  incident_id: string | null
  attempt_count: number | null
  max_attempts: number | null
  cancel_requested_at: string | null
  run_manifest: { manifest: Record<string, unknown>; comparable: boolean; non_comparable_reasons: string[]; root_trace_id: string } | null
}

interface Comparison {
  comparable: boolean
  non_comparable_reasons: string[]
  configuration_differences: Difference[]
  input_differences: Difference[]
}

export const investigated = (j: Job): string | null =>
  j.outcome?.stopped_by !== "already_closed" && j.started_at && j.completed_at ? fmtSpan(Date.parse(j.completed_at) - Date.parse(j.started_at)) : null

const NONE = <span style={{ color: "var(--ink3)" }}>Not recorded</span>
const n = (v: number | null, min = false) => (v === null ? NONE : `${min ? "At least " : ""}${v.toLocaleString("en-US")}`)
const usd = (v: number | null, min: boolean) => (v === null ? NONE : `${min ? "At least " : ""}$${v.toFixed(2)}`)
const scalar = (v: unknown) => (v === null || v === undefined ? "Not set" : typeof v === "string" ? v : JSON.stringify(v))

export function RunDetail({ job }: { job: Job }) {
  const cause = causeLine(job)
  const error = rawError(job)
  const steps = runSteps(job)
  const version = (job.run_manifest?.manifest.provenance as { code_sha?: string } | undefined)?.code_sha
  return (
    <>
      <h3>What happened</h3>
      <ol className="sx-moments">
        {runStory(job).map((s, i) => <li key={i}><span>{fmtTimeUTC(s.at)}</span><span>{s.text}</span></li>)}
      </ol>
      {cause && <><h3>Cause the agent found</h3><p>{cause}</p></>}
      <details className="sx-raw" style={{ marginTop: 16 }}>
        <summary>Technical details</summary>
        {steps.length > 0 && (
          <>
            <h4>Steps and how long each took</h4>
            <ol className="sx-moments">
              {steps.map((s, i) => <li key={i}><span>{fmtSpan(s.ms)}</span><span>{s.text}</span></li>)}
            </ol>
          </>
        )}
        <h4>To look this run up</h4>
        <div style={{ maxWidth: 640 }}>
          <div className="sx-kv"><span className="k">Run ID</span><span className="v sx-mono">{job.id}</span></div>
          {job.run_manifest?.root_trace_id && <div className="sx-kv"><span className="k">Trace ID</span><span className="v sx-mono">{job.run_manifest.root_trace_id}</span></div>}
          {version && <div className="sx-kv"><span className="k">Sentinel version</span><span className="v sx-mono">{version.slice(0, 7)}</span></div>}
          <div className="sx-kv"><span className="k">Attempts</span><span className="v">{job.attempt_count ?? 0} of {job.max_attempts ?? 1} allowed</span></div>
        </div>
        {error && <><h4>Error as recorded</h4><div className="sx-logbox tall">{error}</div></>}
        {job.logs && (
          <details className="sx-raw" style={{ marginTop: 14 }}>
            <summary>Full log</summary>
            <div className="sx-logbox tall">{job.logs}</div>
          </details>
        )}
      </details>
    </>
  )
}

type Recording = { run: LangfuseRun | null; error: string | null }

async function recordingOf(job: Job): Promise<Recording> {
  if (!job.incident_id) return { run: null, error: "This run belongs to no incident" }
  try {
    return { run: (await api.get<LangfuseRun>(`/incidents/${job.incident_id}/langfuse`)).data, error: null }
  } catch (e) {
    const missing = (e as { response?: { status?: number } }).response?.status === 404
    return { run: null, error: missing ? "This server is too old to read Langfuse" : apiErrorDetail(e, "Langfuse could not be read") }
  }
}

const recordingCell = ({ run, error }: Recording): ReactNode => {
  if (run?.session_url) return <a className="sx-link" href={run.session_url} target="_blank" rel="noreferrer">Open the recording</a>
  if (run?.state === "not_connected") return <span style={{ color: "var(--ink3)" }}>Not connected</span>
  return <span style={{ color: "var(--ink3)" }}>{error ?? run?.detail ?? "Not recorded"}</span>
}

/** Pick another run and see the two side by side. */
export function RunCompare({ job, others, clusterId }: { job: Job; others: Job[]; clusterId: string }) {
  const [against, setAgainst] = useState("")
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [found, setFound] = useState<{ other: Job; diff: Comparison; here: Recording; there: Recording } | null>(null)

  const compare = async (otherId: string) => {
    setAgainst(otherId)
    setFound(null)
    setErr(null)
    const other = others.find((o) => o.id === otherId)
    if (!other) return
    setBusy(true)
    try {
      const [{ data: diff }, here, there] = await Promise.all([
        api.get<Comparison>(`/clusters/${clusterId}/jobs/${job.id}/manifest/compare/${other.id}`),
        recordingOf(job),
        recordingOf(other),
      ])
      setFound({ other, diff, here, there })
    } catch (e) {
      setErr(apiErrorDetail(e, "These two runs could not be compared."))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <h3>Compare with another run</h3>
      {!job.run_manifest ? (
        <p>This run ended before it saved its settings, so there is nothing to compare.</p>
      ) : others.length === 0 ? (
        <p>No other run saved its settings yet.</p>
      ) : (
        <select className="sx-input" style={{ maxWidth: 560, marginTop: 10 }} value={against} disabled={busy} onChange={(e) => compare(e.target.value)} aria-label="Run to compare with">
          <option value="">Choose a run</option>
          {others.map((o) => (
            <option key={o.id} value={o.id}>{fmtDateTimeUTC(o.created_at)} UTC, {runSubject(o).name}, {runBadge(o).label.toLowerCase()}</option>
          ))}
        </select>
      )}
      {busy && <p>Reading both runs.</p>}
      {err && <ErrorNote>{err}</ErrorNote>}
      {found && <SideBySide job={job} clusterId={clusterId} {...found} />}
    </>
  )
}

function SideBySide({ job, other, diff, here, there, clusterId }: { job: Job; other: Job; diff: Comparison; here: Recording; there: Recording; clusterId: string }) {
  const lf = [langfuseEffort(here.run), langfuseEffort(there.run)]
  // One source for both columns, or the figures would not be alike.
  const fromLangfuse = lf[0] !== null && lf[1] !== null
  const [a, b] = fromLangfuse ? (lf as [Effort, Effort]) : [ownEffort(job), ownEffort(other)]
  const changes = settingChanges(diff.configuration_differences, job.run_manifest?.manifest, other.run_manifest?.manifest)
  const badge = (j: Job) => { const x = runBadge(j); return <span className={`sx-badge ${x.cls}`}>{x.label}</span> }
  const alert = (j: Job) => { const s = runSubject(j); return s.service ? `${s.name}, on ${s.service}` : s.name }
  const rows: [string, ReactNode, ReactNode][] = [
    ["Status", badge(job), badge(other)],
    ["How it ended", runSentence(job), runSentence(other)],
    ["Alert", alert(job), alert(other)],
    ["Cause found", causeLine(job) ?? NONE, causeLine(other) ?? NONE],
    ["Investigated for", investigated(job) ?? NONE, investigated(other) ?? NONE],
    ["Model calls", n(a.calls, a.minimum), n(b.calls, b.minimum)],
    ["Tool calls", n(a.tools, a.minimum), n(b.tools, b.minimum)],
    ["Failed calls", n(a.errors), n(b.errors)],
    ["Tokens", n(a.tokens, a.minimum), n(b.tokens, b.minimum)],
    ["Model cost", usd(a.cost, a.minimum), usd(b.cost, b.minimum)],
    ["Langfuse", recordingCell(here), recordingCell(there)],
  ]
  const unconnected = here.run?.state === "not_connected"
  const head = <thead><tr><th className="l"><span className="sx-vh">Compared</span></th><th className="l">This run, {fmtDateTimeUTC(job.created_at)}</th><th className="l">The other, {fmtDateTimeUTC(other.created_at)}</th></tr></thead>
  const raw = [...diff.configuration_differences, ...diff.input_differences]
  return (
    <>
      <div className="sx-tblwrap">
        <table className="sx-tbl sx-side">
          {head}
          <tbody>{rows.map(([k, l, r]) => <tr key={k}><td className="l">{k}</td><td className="l">{l}</td><td className="l">{r}</td></tr>)}</tbody>
        </table>
      </div>
      <p className="sx-help">
        {fromLangfuse ? "Calls, tokens and cost are from Langfuse." : "Calls, tokens and cost are from each run’s own record."}
        {unconnected && <> Langfuse is not connected. <Link className="sx-link" href={`/clusters/${clusterId}/team`}>Connect it on the Team page</Link> to record every later run in full.</>}
      </p>
      <h4>{changes.length ? "Settings that were different" : "Both runs had the same settings"}</h4>
      {!diff.comparable && (
        <p>
          These runs were not made under the same conditions{diff.non_comparable_reasons.length ? ` (${diff.non_comparable_reasons.join("; ")})` : ""}, so a
          difference here may not explain a different ending.
        </p>
      )}
      {changes.length > 0 && (
        <div className="sx-tblwrap">
          <table className="sx-tbl sx-side">
            {head}
            <tbody>
              {changes.map((c, i) => (
                <tr key={i}>
                  <td className="l">{c.what}</td>
                  {c.left ? <><td className="l">{c.left}</td><td className="l">{c.right}</td></> : <td className="l" colSpan={2}>{c.right}</td>}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {raw.length > 0 && (
        <details className="sx-raw" style={{ marginTop: 12 }}>
          <summary>Every recorded difference</summary>
          <div className="sx-logbox tall">{raw.map((d) => `${d.path}\n  this run:  ${scalar(d.left)}\n  the other: ${scalar(d.right)}`).join("\n")}</div>
        </details>
      )}
    </>
  )
}
