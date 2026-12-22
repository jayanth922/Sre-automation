"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { ErrorNote, SectionTitle, Spinner, useFreshness } from "@/components/console/ui"
import { Account } from "@/components/console/Account"
import { Markdown } from "@/components/console/Markdown"
import { Points, Report } from "@/components/console/Report"
import { type AuditRow, CallLog, type LangfuseRun } from "@/components/console/Evidence"
import { WhyPanel } from "@/components/console/WhyPanel"
import {
  type Transcript,
 apiErrorDetail,
  fmtDateTimeUTC,
  fmtSpan,
  fmtTimeUTC,
  incidentName,
  incidentService,
  sourceTag,
  sev,
  statusBadge,
  timeAgo,
} from "@/lib/console"
import { accountSentence, accountSpans, actionText, executedActions, totalText } from "@/lib/account"
import { opening, plainText } from "@/lib/markdown"
import { reportParts, sentences, symptom } from "@/lib/plain"
import {
  type AgentMetrics,
  type ApprovalRecord,
  type EvidenceArtifact,
  type GraphStatusLite,
  type JobLite,
  type LiveResult,
  approvalLink,
  approvalsWhy,
  hypothesesWhy,
  isMissing,
  reportSource,
  timelineReports,
} from "@/lib/why"

type LiveResultItem = LiveResult

interface GraphStatus extends GraphStatusLite {
  status: string
  approval?: {
    approval_request_id: string
    action_hash: string
    expires_at: string
  } | null
}

const LIVE_STATUS_TONE: Record<string, string> = {
  EXECUTED: "ok",
  SUCCESS: "ok",
  OK: "ok",
  REVERT_REQUESTED: "ok",
  REFUSED: "warn",
  DENIED: "warn",
  MANUAL_REQUIRED: "warn",
  DRY_RUN: "warn",
  ERROR: "crit",
  FAILED: "crit",
  FAILURE: "crit",
  UNHEALTHY: "crit",
}

function liveStatusTone(status?: string): string {
  return LIVE_STATUS_TONE[(status ?? "").toUpperCase()] ?? "sel"
}

interface GateApproval {
  id: string
  incident_id: string
  workflow_id: string
  gate: "start_fix" | "raise_pr" | "retry_fix" | "close_incident"
  status: "pending" | "approved" | "rejected" | "expired"
  approver_user_id?: string | null
  decided_at?: string | null
  expires_at: string
  created_at: string
}

const GATE_LABEL: Record<GateApproval["gate"], string> = {
  start_fix: "Start the fix",
  raise_pr: "Raise pull request",
  retry_fix: "Retry the fix",
  close_incident: "Hand off to manual review",
}

function pretty(s: string): string {
  return s.replace(/[_-]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase())
}

/** The specialists sign their findings with another name than the supervisor
 *  calls them by; one name each is enough. */
const ANSWERED: Record<string, string> = {
  "Kubernetes Infrastructure Agent": "Kubernetes Specialist answered",
  "Performance Metrics Agent": "Prometheus Specialist answered",
  "Application Logs Agent": "Loki Specialist answered",
  "Code Change Intelligence Agent": "GitHub Specialist answered",
  "Operational Runbooks Agent": "Runbooks Specialist answered",
}

const LONG = 320

/** What the agent wrote at one step: its opening, with the rest one click away. */
function StepText({ text }: { text: string }) {
  // Prose goes one sentence to a line; a laid-out document keeps its layout.
  if (!/(^|\s)#{2,}\s|^\s*([-*+]|\d+[.)]|\||```)\s?/m.test(text)) {
    const points = text.split("\n").map((l) => l.replace(/^[\s↳•🔒⏸️✅⚠️]+/u, "")).filter(Boolean).flatMap(sentences)
    if (points.length > 1) return <div className="ed" style={{ whiteSpace: "normal" }}><Points points={points} /></div>
  }
  // A report squeezed onto one line and cut short reads as noise; the calls
  // behind it are laid out under the evidence.
  if (/\S #{2,} /.test(text) && !text.includes("\n")) {
    const lines = text.replace(/\s(#{2,} )/g, "\n\n$1").replace(/ - (?=\*\*|[A-Z`])/g, "\n- ")
    return (
      <>
        <div className="ed" style={{ whiteSpace: "normal" }}>What it checked and what came back is under <a href="#evidence">Evidence it read</a>.</div>
        <details>
          <summary className="sx-tracesum">Show the start of its report</summary>
          <div style={{ marginTop: 10 }}><Markdown text={lines} /></div>
        </details>
      </>
    )
  }
  if (text.length <= LONG) return <div className="ed" style={{ whiteSpace: "normal" }}><Markdown text={text} /></div>
  return (
    <>
      <div className="ed">{opening(plainText(text) || text, LONG)}</div>
      <details>
        <summary className="sx-tracesum">Read all of it</summary>
        <div style={{ marginTop: 10 }}><Markdown text={text} /></div>
      </details>
    </>
  )
}

type RunEvidence = {
  job_name?: string
  status?: string
  signature_found?: boolean
  signature_line?: number | null
  excerpt_start_line?: number
  excerpt?: string[]
  excerpt_kind?: "signature" | "tail"
  total_lines?: number
}

const VERDICT_TONE: Record<string, string> = { RESOLVED: "ok", REGRESSED: "crit", INCONCLUSIVE: "warn" }
const RUN_TONE: Record<string, string> = { SUCCEEDED: "ok", FAILED: "crit" }

function asRun(v: unknown): RunEvidence | null {
  return v && typeof v === "object" ? (v as RunEvidence) : null
}

// One card per sandbox verdict: the claim, the two runs side by side, and the
// proof behind folds. Excerpts are bounded server-side (run_evidence), never full logs.
function SandboxVerifyCard({ codeFix }: { codeFix: Record<string, unknown> }) {
  const status = String(codeFix.status ?? "")
  const detail = typeof codeFix.detail === "string" ? codeFix.detail : ""
  const patch = typeof codeFix.diff === "string" ? codeFix.diff : ""
  const evidence = (codeFix.evidence ?? {}) as Record<string, unknown>
  const runs: [string, RunEvidence | null][] = [
    ["Before patch", asRun(evidence.baseline)],
    ["After patch", asRun(evidence.candidate)],
  ]
  const hasRuns = runs.some(([, r]) => r)
  return (
    <div className="sx-vx">
      <div className="sx-vx-head">
        <span className={`sx-badge ${VERDICT_TONE[status] ?? "warn"}`}>{status || "UNKNOWN"}</span>
        <span className="sx-vx-detail">{detail}</span>
      </div>
      {hasRuns && (
        <div className="sx-vx-grid" role="table" aria-label="Sandbox runs">
          <span role="columnheader" />
          {runs.map(([label]) => <span key={label} role="columnheader" className="h">{label}</span>)}
          <span role="rowheader" className="k">Run ended</span>
          {runs.map(([label, r]) => (
            <span key={label} role="cell">
              {r?.status
                ? <span className={`sx-badge ${RUN_TONE[r.status] ?? "warn"}`}>{r.status}</span>
                : <span className="na">not run</span>}
            </span>
          ))}
          <span role="rowheader" className="k">Failure signature</span>
          {runs.map(([label, r]) => (
            <span key={label} role="cell" className={r?.signature_found ? "hit" : undefined}>
              {!r ? <span className="na">—</span>
                : r.signature_found ? `present on line ${r.signature_line}` : "absent"}
            </span>
          ))}
        </div>
      )}
      {runs.map(([label, r]) =>
        r?.excerpt && r.excerpt.length > 0 ? (
          <details key={label}>
            <summary className="sx-tracesum">
              {label}: log {r.excerpt_kind === "signature" ? "around the failure" : "ending"}
              {" "}({r.excerpt.length} of {r.total_lines ?? r.excerpt.length} lines)
            </summary>
            <pre className="sx-logbox">
              {r.excerpt.map((line, i) => {
                const n = (r.excerpt_start_line ?? 1) + i
                return (
                  <div key={i} className={n === r.signature_line ? "er" : undefined}>
                    <span className="sx-vx-ln">{n}</span>{line}
                  </div>
                )
              })}
            </pre>
          </details>
        ) : null,
      )}
      {patch && (
        <details>
          <summary className="sx-tracesum">Patch under test, {patch.split("\n").length} lines</summary>
          <pre className="sx-logbox">{patch}</pre>
        </details>
      )}
    </div>
  )
}

export default function IncidentConsolePage() {
  const { id, incidentId } = useParams<{ id: string; incidentId: string }>()
  const { received, connected } = useLiveStream(incidentId)
  const [tx, setTx] = useState<Transcript | null>(null)
  const [txErr, setTxErr] = useState<{ missing: boolean; detail: string } | null>(null)
  const [status, setStatus] = useState<GraphStatus | null>(null)
  const [statusErr, setStatusErr] = useState<string | null>(null)
  const [agent, setAgent] = useState<AgentMetrics | null>(null)
  const [agentErr, setAgentErr] = useState<string | null>(null)
  // The run manifest lives on the incident's job; the job list is the only
  // route that maps an incident to its jobs.
  const [jobs, setJobs] = useState<JobLite[] | null>(null)
  const [jobsErr, setJobsErr] = useState<string | null>(null)
  // Each approval request: the plan hash it bound, who decided it, when it lapses.
  const [approvals, setApprovals] = useState<ApprovalRecord[] | null>(null)
  const [approvalsErr, setApprovalsErr] = useState<string | null>(null)
  // The specialists' stored transcripts, listed here and read one at a time.
  const [artifacts, setArtifacts] = useState<EvidenceArtifact[] | null>(null)
  const [artifactsErr, setArtifactsErr] = useState<string | null>(null)
  // The full recording of the run, when the organization keeps one.
  const [langfuse, setLangfuse] = useState<LangfuseRun | null>(null)
  const [langfuseErr, setLangfuseErr] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [gates, setGates] = useState<GateApproval[]>([])
  const [updatedAt, setUpdatedAt] = useState(0)
  const lastSeen = useRef(received)
  const [audit, setAudit] = useState<AuditRow[] | null>(null)
  const [auditBusy, setAuditBusy] = useState(false)
  const [auditErr, setAuditErr] = useState<string | null>(null)

  const loadTranscript = useCallback(async () => {
    try {
      const { data } = await api.get<Transcript>(`/incidents/${incidentId}/transcript`)
      setTx(data)
      setUpdatedAt(Date.now())
      setTxErr(null)
    } catch (e) {
      const status = (e as { response?: { status?: number } }).response?.status
      setTxErr({ missing: status === 404, detail: apiErrorDetail(e, "the API may be unreachable.") })
    } finally {
      setLoading(false)
    }
  }, [incidentId])

  const loadStatus = useCallback(async () => {
    try {
      const { data } = await api.get<GraphStatus>(`/incidents/${incidentId}/status`)
      setStatus(data)
      setStatusErr(null)
    } catch (e) {
      // Keep the last good state on screen; the panel says the refresh failed.
      setStatusErr(apiErrorDetail(e, "the request failed"))
    }
  }, [incidentId])

  const loadAgent = useCallback(async () => {
    try {
      const { data } = await api.get<AgentMetrics>(`/incidents/${incidentId}/agent-metrics`)
      setAgent(data)
      setAgentErr(null)
    } catch (e) {
      setAgentErr(apiErrorDetail(e, "the request failed"))
    }
  }, [incidentId])

  const loadJobs = useCallback(async () => {
    try {
      const { data } = await api.get<JobLite[]>(`/clusters/${id}/jobs`)
      setJobs(data)
      setJobsErr(null)
    } catch (e) {
      setJobsErr(apiErrorDetail(e, "the request failed"))
    }
  }, [id])

  const loadApprovals = useCallback(async () => {
    try {
      const { data } = await api.get<ApprovalRecord[]>(`/incidents/${incidentId}/approvals`)
      setApprovals(data)
      setApprovalsErr(null)
    } catch (e) {
      setApprovalsErr(apiErrorDetail(e, "the request failed"))
    }
  }, [incidentId])

  const loadEvidence = useCallback(async () => {
    try {
      const { data } = await api.get<EvidenceArtifact[]>(`/incidents/${incidentId}/evidence`)
      setArtifacts(data)
      setArtifactsErr(null)
    } catch (e) {
      setArtifactsErr(apiErrorDetail(e, "the request failed"))
    }
  }, [incidentId])

  const loadLangfuse = useCallback(async () => {
    try {
      const { data } = await api.get<LangfuseRun>(`/incidents/${incidentId}/langfuse`)
      setLangfuse(data)
      setLangfuseErr(null)
    } catch (e) {
      const missing = (e as { response?: { status?: number } }).response?.status === 404
      setLangfuseErr(missing ? "This server is too old to read Langfuse." : `Couldn’t read Langfuse: ${apiErrorDetail(e, "the request failed")}`)
    }
  }, [incidentId])

  const loadGates = useCallback(async () => {
    try {
      const { data } = await api.get<GateApproval[]>(`/incidents/${incidentId}/remediation-gates`)
      setGates(data)
    } catch {
      /* deterministic pipeline may not be in play for this incident */
    }
  }, [incidentId])

  // On demand, not on mount. This is the one response on the page whose size
  // scales with how long the agent ran - full tool arguments and results - and
  // an operator wants it only when the timeline above left a question open.
  const loadAudit = async () => {
    setAuditBusy(true)
    setAuditErr(null)
    try {
      const { data } = await api.get<AuditRow[]>(`/incidents/${incidentId}/logs`)
      setAudit(data)
    } catch (e) {
      const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
      setAuditErr(typeof d === "string" ? d : "Could not read the flight recorder.")
    } finally {
      setAuditBusy(false)
    }
  }

  useEffect(() => {
    loadTranscript()
    loadStatus()
    loadAgent()
    loadGates()
    loadJobs()
    loadApprovals()
    loadEvidence()
  }, [loadTranscript, loadStatus, loadAgent, loadGates, loadJobs, loadApprovals, loadEvidence])

  // Read again when the incident closes, not on every step: it is another
  // service, and it only has the whole run once the run is over.
  const resolved = tx?.incident.status === "resolved"
  useEffect(() => { loadLangfuse() }, [loadLangfuse, resolved])

  // Graph state and gates can change without a stream frame (an interrupt
  // waiting on a person), so they are polled while the incident is live. A
  // resolved incident has nothing left to wait on; a reopen arrives as a frame.
  useEffect(() => {
    if (resolved) return
    const t = setInterval(() => {
      loadStatus()
      loadGates()
      loadApprovals()
    }, 8000)
    return () => clearInterval(t)
  }, [resolved, loadStatus, loadGates, loadApprovals])

  // A new WebSocket frame for this incident → refetch canonical transcript.
  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      loadTranscript()
      loadStatus()
      loadAgent()
      loadGates()
      loadJobs()
      loadApprovals()
      loadEvidence()
    }
  }, [received, loadTranscript, loadStatus, loadAgent, loadGates, loadJobs, loadApprovals, loadEvidence])

  const freshness = useFreshness(updatedAt)

  if (loading) {
    return (
      <ConsolePage crumb={<Link href={`/clusters/${id}/incidents`}>Incidents</Link>} title="Incident" live={connected}>
        <Spinner />
      </ConsolePage>
    )
  }

  if (!tx) {
    return (
      <ConsolePage crumb={<Link href={`/clusters/${id}/incidents`}>Incidents</Link>} title={txErr?.missing ? "Incident not found" : "Incident"} live={false}>
        {txErr?.missing ? (
          <div className="sx-empty">No incident with this id exists in your organization. It may have been deleted, or the link may be cut short.</div>
        ) : (
          <ErrorNote>Couldn’t load this incident: {txErr?.detail}</ErrorNote>
        )}
      </ConsolePage>
    )
  }

  // The incident endpoints are org-scoped, not cluster-scoped:
  // `get_owned_incident` joins on `Cluster.org_id`, so this page will happily
  // load a sibling cluster's incident and render it under this cluster's
  // breadcrumb, navigation and rail. No call on the page has a cluster in its
  // path, so nothing fails and everything still looks right. The URL asserts which cluster this is; if the incident disagrees, the URL is
  // wrong and the page should say so rather than quietly present the wrong
  // cluster's investigation as this one's.
  if (tx.incident.cluster_id !== id) {
    return (
      <ConsolePage crumb={<Link href={`/clusters/${id}/incidents`}>Incidents</Link>} title="Incident not found" live={false}>
        <div className="sx-empty">
          This incident belongs to a different cluster. Open it from that
          cluster&apos;s incident list.
        </div>
      </ConsolePage>
    )
  }

  const inc = tx.incident
  const sv = sev(inc.severity)
  const sb = statusBadge(inc.status, inc.summary)
  // human_message/assistant_message are chat turns — communication now
  // happens in the incident's Slack thread, so the investigation timeline
  // shows only the agent's actual OODA-loop artifacts (findings, decisions,
  // plans, actions, trace steps), not a conversation log.
  const CHAT_EVENT_TYPES = new Set(["human_message", "assistant_message"])
  const events = tx.events.filter((e) => !CHAT_EVENT_TYPES.has(e.event_type))
  // The durable incident row remains authoritative when the graph or
  // checkpointer is temporarily unavailable, so the approval cue must not
  // disappear merely because `/status` cannot inspect the interrupt.
  const awaitingApproval = status?.status === "WAITING_APPROVAL" || inc.status === "awaiting_approval"

  // One act report for the whole page, chosen and labelled by reportSource:
  // the act step's timeline record, else graph state's copy (kept under
  // `values.metadata`), else the approval request's plan. Reading
  // `values.act_report`, which no writer sets, left the live copy unused.
  const whySource = reportSource(status, statusErr, timelineReports(events))
  const actReport = isMissing(whySource) ? null : whySource.value.report
  const liveResults: LiveResultItem[] = actReport?.live_results ?? []
  const normalizedTranscript: LiveResultItem[] = (actReport?.executed ?? []).map((a) => ({
    action_type: a.action_type,
    target: a.target,
    command: a.command,
    status: a.decision === "autonomous" ? "EXECUTED" : a.decision ? "MANUAL_REQUIRED" : undefined,
    detail: a.rollback_command ? `rollback: ${a.rollback_command}` : undefined,
  }))
  // What the act step ran wins over the plan's dry-run preview.
  const actions: LiveResultItem[] = liveResults.length > 0 ? liveResults : normalizedTranscript
  const aggregateDecision = actReport?.aggregate_decision
  // The act report's own summary says how many actions were dry-run first; only
  // autonomous actions are, so the page must not claim it for every decision.
  const actSummary = actReport?.summary
  const verification = actReport?.verification
  const pendingGates = gates.filter((g) => g.status === "pending")

  // The three answers at the top. Each falls back to why it has none.
  const service = incidentService(inc.title)
  const hyp = hypothesesWhy(events, status)
  const lastRanked = isMissing(hyp) ? undefined : [...hyp.value].reverse().find((r) => !isMissing(r.ranking) && r.ranking.value.length > 0)
  const topCause = lastRanked && !isMissing(lastRanked.ranking) ? lastRanked.ranking.value[0].hypothesis : null
  const short = tx.summary ? reportParts(tx.summary)?.short : undefined
  const cause = short?.replace(/\s+/g, " ") ?? topCause ?? (tx.summary ? plainText(tx.summary) : "")
  const executed = executedActions(actReport)
  const planned = actReport?.action_reports ?? []
  const approvalView = approvalsWhy(approvals, approvalsErr, approvalLink(whySource, events))
  const closedBy = isMissing(approvalView.rows) ? null : (approvalView.rows.value.find((r) => r.link) ?? approvalView.rows.value[0])
  // Runs from before the supervisor opened its own timeline start with the
  // automatic cluster check, which reads as if a specialist took the lead.
  const unannounced = events[0]?.event_type === "finding" && events.some((e) => e.event_type === "decision")
  const recorded = langfuse?.state === "ready" && !!langfuse.session_url
  const upper = (t: string) => t.charAt(0).toUpperCase() + t.slice(1)
  const now = updatedAt || new Date(inc.created_at).getTime()
  const opened = new Date(inc.created_at).getTime()
  const sinceOpen = (iso: string) => `${fmtSpan(new Date(iso).getTime() - opened)} in`

  return (
    <ConsolePage
      crumb={
        <>
          <Link href={`/clusters/${id}/incidents`}>Incidents</Link>
          {service && <span>on <Link href={`/clusters/${id}/services/${encodeURIComponent(service)}`}>{service}</Link></span>}
        </>
      }
      title={incidentName(inc.title)}
      live={connected}
      updated={freshness}
    >
      <Account
        sentence={[symptom(inc.title, inc.status === "resolved"), accountSentence(inc, actReport, awaitingApproval)].filter(Boolean).join(" ")}
        context={
          <>
            <span className={`sx-badge ${sb.cls}`}>{sb.label}</span>
            <span className={`sx-badge ${sv.tone === "sel" ? "neutral" : sv.tone}`}>{sv.label}</span>
            <span title={fmtDateTimeUTC(inc.created_at)}>Opened {timeAgo(inc.created_at)}</span>
            <span>{totalText(inc, now)}</span>
          </>
        }
        spans={accountSpans(inc, events, approvals, now)}
        answers={[
          {
            q: "Cause",
            a: cause ? <Points points={sentences(cause)} /> : "The agent has not named a cause.",
            note: short || topCause ? "This is the agent’s diagnosis, not a confirmed fact." : undefined,
          },
          {
            q: executed.length > 0 ? "Fix" : planned.length > 0 ? "Proposed fix" : "Fix",
            a: executed.length > 0
              ? executed.map((x) => upper(actionText(x, "done"))).join(". ")
              : planned.length > 0
                ? planned.map((x) => upper(actionText(x, "todo"))).join(". ")
                : "No change was made.",
            note: closedBy
              ? `${upper(closedBy.status.label)}${isMissing(closedBy.approver) ? "" : ` by ${closedBy.approver.value}`}`
              : undefined,
          },
          {
            q: "Did it work?",
            a: verification
              ? <><span className={`sx-badge ${liveStatusTone(verification.status === "RESOLVED" ? "OK" : verification.status)}`}>{verification.status === "RESOLVED" ? "Recovered" : upper((verification.status || "unknown").toLowerCase())}</span></>
              : executed.length > 0 ? "No recovery check was recorded." : "Nothing ran, so there is nothing to check.",
            note: verification?.detail ? upper(verification.detail) : undefined,
          },
        ]}
      />

      <div className="sx-console">
        <div>
          {tx.summary && (
            <>
              <SectionTitle title="The agent’s report" />
              <Report text={tx.summary} />
            </>
          )}

          <WhyPanel
            clusterId={id}
            incidentId={incidentId}
            source={whySource}
            metrics={agent}
            metricsError={agentErr}
            jobs={jobs}
            jobsError={jobsErr}
            approvals={approvals}
            approvalsError={approvalsErr}
            approvalLink={approvalLink(whySource, events)}
            events={events}
            artifacts={artifacts}
            artifactsError={artifactsErr}
            status={status}
            langfuse={langfuse}
            langfuseError={langfuseErr}
          >
          <div id="steps" className="sx-secttl" style={{ marginBottom: 14 }}>
            <h2>The investigation, step by step</h2>
            <span className="meta">{events.length} steps</span>
          </div>

          {events.length === 0 ? (
            <div className="sx-empty">The agent has not recorded a step yet. Steps appear here as it works.</div>
          ) : (
            <>
            {unannounced && (
              <div className="sx-ev">
                <div className="rl"><div className="node" /><div className="ln" /></div>
                <div className="c2">
                  <div className="et">The alert came in</div>
                  <div className="ed" style={{ whiteSpace: "normal" }}>
                    Sentinel always reads the state of the cluster first, before the supervisor plans anything. That way the
                    plan starts from facts. The supervisor takes over right after.
                  </div>
                </div>
              </div>
            )}
            {events.map((ev, idx) => {
              if (ev.event_type === "trace_step") {
                const step = String(ev.payload?.step ?? ev.title ?? "step")
                const status = String(ev.payload?.status ?? "")
                const badgeCls =
                  status === "SUCCEEDED" ? "ok" : status === "FAILED" || status === "REFUSED" ? "crit"
                  : status === "STARTED" ? "sel" : "warn"
                const diff = typeof ev.payload?.diff === "string" ? ev.payload.diff : ""
                const logs = typeof ev.payload?.logs === "string" ? ev.payload.logs : ""
                const blob = diff || logs
                return (
                  <div className="sx-ev sx-trace" key={ev.id ?? ev.sequence ?? idx}>
                    <div className="rl">
                      <div className={`node trace ${status === "STARTED" ? "pulse" : ""}`} />
                      {idx < events.length - 1 && <div className="ln" />}
                    </div>
                    <div className="c2">
                      <div className="et">
                        {pretty(step)}
                        <span className={`sx-badge ${badgeCls}`} style={{ marginLeft: 8 }}>{status}</span>
                      </div>
                      {ev.content && <StepText text={ev.content} />}
                      {blob && (
                        <details>
                          <summary className="sx-tracesum">{diff ? "Show the diff" : "Show the logs"}</summary>
                          <pre className="sx-logbox">{blob}</pre>
                        </details>
                      )}
                      <div className="src">
                        {String(ev.payload?.source ?? "executor")}, <span title={fmtDateTimeUTC(ev.created_at)}>{sinceOpen(ev.created_at)}</span>
                      </div>
                    </div>
                  </div>
                )
              }
              const codeFix = ev.payload?.source === "sandbox_workflow" ? ev.payload?.code_fix : null
              if (codeFix && typeof codeFix === "object") {
                return (
                  <div className="sx-ev" key={ev.id ?? ev.sequence ?? idx}>
                    <div className="rl">
                      <div className="node" />
                      {idx < events.length - 1 && <div className="ln" />}
                    </div>
                    <div className="c2">
                      <div className="et">{ev.title || "Sandbox verification"}</div>
                      <SandboxVerifyCard codeFix={codeFix as Record<string, unknown>} />
                      <div className="src">
                        Tested in a sandbox, <span title={fmtDateTimeUTC(ev.created_at)}>{sinceOpen(ev.created_at)}</span>
                      </div>
                    </div>
                  </div>
                )
              }
              const tag = sourceTag(ev)
              const rawConf = typeof ev.payload?.confidence === "number" ? (ev.payload.confidence as number) : null
              const conf = rawConf === null ? null : Math.round(rawConf <= 1 ? rawConf * 100 : rawConf)
              const confidenceLabel = ev.payload?.confidence_calibrated === true
                ? "calibrated probability"
                : "self-reported, uncalibrated"
              return (
                <div className="sx-ev" key={ev.id ?? ev.sequence ?? idx}>
                  <div className="rl">
                    <div className="node" />
                    {idx < events.length - 1 && <div className="ln" />}
                  </div>
                  <div className="c2">
                    <div className="et">
                      {ev.event_type === "decision" && typeof ev.payload?.next_label === "string"
                        ? ev.payload.next_agent === "aggregate" ? "Pulled the findings together" : `Asked the ${ev.payload.next_label}`
                        : idx === 0 && unannounced ? "First look at the cluster"
                        : ev.event_type === "summary" ? "Wrote the report above"
                        : ANSWERED[ev.title ?? ""] ?? ev.title ?? pretty(ev.event_type)}
                      {conf !== null && (
                        <span className="sx-conf">
                          {confidenceLabel}
                          <span className="sx-cbar">
                            <span style={{ width: `${conf}%` }} />
                          </span>
                          {conf}%
                        </span>
                      )}
                    </div>
                    {ev.content && ev.event_type !== "summary" && <StepText text={ev.content} />}
                    <div className="src">
                      {tag && <span className="sx-t2">{tag.label}</span>}
                      <span title={fmtDateTimeUTC(ev.created_at)}>{sinceOpen(ev.created_at)}</span>
                    </div>
                  </div>
                </div>
              )
            })}
            </>
          )}

          </WhyPanel>

          {/* Langfuse has every call, laid out better than a list can. */}
          {!recorded && <details id="calls" className="sx-fold" style={{ marginTop: 0 }} onToggle={(e) => { if (e.currentTarget.open && audit === null && !auditBusy) loadAudit() }}>
            <summary>Every tool call <span className="meta">what was asked and what came back</span></summary>
            {auditBusy && <div className="sx-help">Loading the tool calls.</div>}
            {auditErr && (
              <div className="sx-empty err" role="alert">
                {auditErr}{" "}
                <button className="sx-link" onClick={loadAudit} disabled={auditBusy}>Try again</button>
              </div>
            )}
            {audit?.length === 0 && (
              <div className="sx-empty">No tool call is on file. Either none ran, or this incident is older than the recorder.</div>
            )}
            {audit && audit.length > 0 && (
              <>
                <CallLog rows={audit} />
                <div className="sx-dry">
                  {audit.length} {audit.length === 1 ? "call" : "calls"}, in the order they ran. Secrets are removed before anything is stored.
                </div>
              </>
            )}
          </details>}
        </div>

        <aside className="sx-side">
          {gates.length > 0 && (
            <div className="sx-remedy">
              <div className="h">Approval steps</div>
              {gates.map((g) => (
                <div className="sx-action" key={g.id}>
                  <div className="at">
                    <span
                      className={`sx-badge ${
                        g.status === "approved" ? "ok" : g.status === "pending" ? "person" : "neutral"
                      }`}
                    >
                      {upper(g.status)}
                    </span>
                    {GATE_LABEL[g.gate]}
                  </div>
                  {g.status === "pending" && (
                    <div className="ad">Expires at {fmtTimeUTC(g.expires_at)} UTC.</div>
                  )}
                </div>
              ))}
              {pendingGates.length > 0 && (
                <div className="sx-dry">
                  {`Approve or deny from the incident's Slack thread ("approve ${pendingGates[0].gate.replace(/_/g, "-")}" / "deny ${pendingGates[0].gate.replace(/_/g, "-")}").`}
                </div>
              )}
            </div>
          )}

          {inc.status === "pending_acknowledgment" && (
            <div className="sx-remedy">
              <div className="h">Needs acknowledgment</div>
              <div className="sx-action">
                <div className="at">
                  The recovery check passed
                </div>
                <div className="ad">It is not marked resolved until a person confirms it.</div>
              </div>
              <div className="sx-dry">{`Reply "acknowledge" in the incident's Slack thread to mark this resolved.`}</div>
            </div>
          )}

          {(actions.length > 0 || awaitingApproval) && (
            <div className="sx-remedy">
              <div className="h">{liveResults.length > 0 ? "What it ran" : "Proposed fix"}</div>
              {actions.length === 0 ? (
                <div className="sx-action">
                  <div className="at">
                    Sentinel has a fix ready
                  </div>
                  <div className="ad">Severity {sv.label}. Execution is paused pending approval.</div>
                </div>
              ) : (
                actions.map((a, i) => {
                  const tone = liveStatusTone(a.status)
                  return (
                    <div className="sx-action" key={i}>
                      <div className="at">
                        <span className={`sx-badge ${tone}`}>{upper((a.status || "pending").toLowerCase().replace(/_/g, " "))}</span>
                        {upper((a.action_type || "action").replace(/_/g, " "))}
                        {a.target && <span style={{ fontWeight: 400 }}>{a.target}</span>}
                      </div>
                      {a.command && <div className="sx-logbox">{a.command}</div>}
                      {a.detail && (a.detail.startsWith("{")
                        ? <details><summary className="sx-tracesum">Full result</summary><div className="sx-logbox">{a.detail}</div></details>
                        : <div className="ad">{a.detail}</div>)}
                    </div>
                  )
                })
              )}
              {aggregateDecision && (
                <div className="sx-dry">
                  Plan decision: {aggregateDecision.replace(/_/g, " ")}.
                  {actSummary ? ` ${actSummary}` : ""}
                </div>
              )}
              {awaitingApproval && (
                <div className="sx-dry">{`Reply "approve fix" in the incident's Slack thread to run it.`}</div>
              )}
            </div>
          )}

          {agent && agent.total_runs > 0 && (
            <div className="sx-remedy">
              <div className="h">Time spent by the agent</div>
              <div className="sx-kv"><span className="k">Working time</span><span className="v">{(agent.total_ms / 1000).toFixed(1)}s</span></div>
              <div className="sx-kv"><span className="k">Steps run</span><span className="v">{agent.total_runs}</span></div>
              {agent.total_errors > 0 && (
                <div className="sx-kv"><span className="k">Errors</span><span className="v" style={{ color: "var(--crit)" }}>{agent.total_errors}</span></div>
              )}
              {Object.entries(agent.nodes)
                .sort((a, b) => b[1].total_ms - a[1].total_ms)
                .slice(0, 5)
                .map(([name, n]) => (
                  <div className="sx-kv" key={name}>
                    <span className="k">{upper(name.replace(/_/g, " "))}</span>
                    <span className="v">{n.runs} × {(n.avg_ms / 1000).toFixed(1)}s</span>
                  </div>
                ))}
            </div>
          )}

          <nav className="sx-remedy" aria-label="On this page">
            <div className="h">On this page</div>
            {[["why", "Why it chose this"], ["evidence", "Evidence it read"], ["steps", "Step by step"], ["learned", "What it learned"], ["run", "Run record"], ...(recorded ? [] : [["calls", "Every tool call"]])].map(([to, label]) => (
              <a key={to} href={`#${to}`} className="sx-link" style={{ display: "block", padding: "4px 0", textDecoration: "none", width: "fit-content" }}
                onClick={() => { const el = document.getElementById(to); if (el instanceof HTMLDetailsElement) el.open = true }}>
                {label}
              </a>
            ))}
          </nav>
        </aside>
      </div>
    </ConsolePage>
  )
}
