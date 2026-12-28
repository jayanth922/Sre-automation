// The account of an incident: what happened in one sentence, and how long each
// part of it took. Built only from recorded facts. A part with no recorded end
// is named as such, never timed by guess.

import { type Incident, fmtSpan, incidentName, incidentService, statusBadge } from "./console.ts"
import type { ActReport, ApprovalRecord, TimelineEventLite } from "./why.ts"

const VERB: Record<string, [done: string, todo: string]> = {
  rollback: ["rolled back", "roll back"],
  restart: ["restarted", "restart"],
  scale: ["scaled", "scale"],
  recreate_pod: ["recreated a pod of", "recreate a pod of"],
  patch: ["patched", "patch"],
  config_change: ["changed the configuration of", "change the configuration of"],
  // The tool opens a pull request; a person still has to merge it.
  revert_commit: ["opened a pull request to revert a commit in", "open a pull request to revert a commit in"],
  revert_pr: ["opened a pull request to revert a change in", "open a pull request to revert a change in"],
  code_fix: ["wrote a code fix for", "write a code fix for"],
  escalate: ["asked a person to look at", "ask a person to look at"],
  inspect: ["inspected", "inspect"],
}

interface Act { action_type?: string | null; target?: string | null }

/** The part of an act report that says how things ended. */
export interface OutcomeLite {
  live_results?: (Act & { status?: string | null; detail?: string | null })[]
  verification?: { status?: string | null } | null
  pull_request?: boolean
}

export function actionText(a: Act, tense: "done" | "todo"): string {
  const type = a.action_type ?? "action"
  const v = VERB[type]
  const target = a.target || "its target"
  if (v) return `${v[tense === "done" ? 0 : 1]} ${target}`
  return `${tense === "done" ? "ran" : "run"} ${type.replace(/_/g, " ")} on ${target}`
}

const joined = (xs: string[]) => (xs.length < 2 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs[xs.length - 1]}`)

export function executedActions(report: OutcomeLite | null) {
  return (report?.live_results ?? []).filter((r) => /^(EXECUTED|SUCCESS)$/i.test(r.status ?? ""))
}

/** How the executor starts the result of a write that was already in place. */
export const NO_WRITE = "no write:"

/** Actions that run but alter nothing. */
const HARMLESS = new Set(["escalate", "inspect"])

export const changesMade = (r: OutcomeLite | null) => executedActions(r)
  .filter((r) => !HARMLESS.has(r.action_type ?? "") && !r.detail?.startsWith(NO_WRITE))
export const askedForPerson = (r: OutcomeLite | null) => executedActions(r).some((a) => a.action_type === "escalate")

/** Where an approval stands: a person still has to answer, nobody answered in
 *  time, they said yes and the fix has not reported back yet, or the incident
 *  was closed before it did. */
export type FixPhase = "waiting" | "expired" | "running" | "unreported" | "stopped" | null

const STILL_ACTING = new Set<Incident["status"]>(["open", "investigating", "awaiting_approval", "remediation_in_progress"])

/** The approval record settles this, not the incident's status: the status
 *  stays "awaiting approval" until the fix makes its first change, and the
 *  graph still shows its pause while the approved fix starts. */
export function fixPhase(
  status: Incident["status"],
  graphStatus: string | null | undefined,
  events: readonly TimelineEventLite[],
  approvals: readonly ApprovalRecord[] | null,
  stopped = false,
): FixPhase {
  const ms = (iso?: string | null) => (iso ? new Date(iso).getTime() : NaN)
  const last = (type: string) => Math.max(-Infinity, ...events.filter((e) => e.event_type === type).map((e) => ms(e.created_at)).filter((t) => !Number.isNaN(t)))
  const newest = [...(approvals ?? [])].sort((a, b) => ms(a.created_at) - ms(b.created_at)).at(-1)
  if (newest?.status === "approved") {
    const decided = ms(newest.decided_at)
    const over = Math.max(last("act"), last("remediation_interrupted")) >= decided
    // A later plan can ask before its approval record has loaded here.
    if (!(last("approval") > decided)) {
      if (over) return null
      return STILL_ACTING.has(status) ? "running" : status === "resolved" ? "unreported" : null
    }
  }
  // The graph stays paused after the deadline, so it cannot be what decides.
  if (newest?.effective_status === "expired" && !(last("approval") > ms(newest.expires_at))) {
    // A code fix that already started asks at its own gates, which codeFix() reads.
    return events.some(fromFixWorkflow) ? null : "expired"
  }
  if (status === "resolved") return null
  if (newest?.status === "rejected" && !(last("approval") > ms(newest.decided_at))) return null
  if (graphStatus === "WAITING_APPROVAL" || status === "awaiting_approval") return "waiting"
  // A cancelled run leaves the incident "investigating" with nobody on it.
  if (stopped && status === "investigating") return "stopped"
  return status === "remediation_in_progress" && last("act") === -Infinity ? "running" : null
}

const fromFixWorkflow = (e: TimelineEventLite) =>
  (e.payload as { source?: string } | null | undefined)?.source === "incident_remediation_workflow"

export interface CodeFix { label: string; cls: string; sentence: string; worked: string }

/** Where a code fix stands, by its workflow's newest event. The incident itself
 *  reads "investigated" all the while. Null when there is no fix, or it ended
 *  without a pull request. */
export function codeFix(events: readonly TimelineEventLite[]): CodeFix | null {
  const step = events
    .filter(fromFixWorkflow)
    .map((e) => e.payload as { gate?: string; status?: string })
    .at(-1)
  const waits = (what: string, worked: string): CodeFix => ({ label: "Waiting for approval", cls: "warn", sentence: `${what} The live service has not been changed.`, worked })
  const passed = "The fix passed its test."
  switch (`${step?.gate} ${step?.status}`) {
    case "generate_patch PENDING":
      return { label: "Writing a fix", cls: "sel", sentence: "Sentinel is writing a code fix. The live service has not been changed.", worked: "The fix is still being written." }
    case "generate_patch APPROVED":
    case "start_fix PENDING":
      return waits("Sentinel wrote a code fix and is waiting for a person to approve testing it.", "The fix has not been tested yet.")
    case "start_fix APPROVED":
    case "retry_fix APPROVED":
      return { label: "Testing the fix", cls: "sel", sentence: "Sentinel is testing its code fix in an isolated container. The live service has not been changed.", worked: "The test is running." }
    case "retry_fix PENDING":
      return waits("Sentinel’s code fix failed, and it is waiting for a person to approve another try.", "Not yet. The last try failed.")
    case "raise_pr PENDING":
      return waits("Sentinel’s code fix passed its test, and it is waiting for a person to approve opening the pull request.", `${passed} The live service has not been changed.`)
    case "raise_pr APPROVED":
      return { label: "Opening a pull request", cls: "sel", sentence: "Sentinel is opening a pull request with its tested code fix.", worked: `${passed} The live service has not been changed.` }
    case "raise_pr PR_CREATED":
      return { label: "Pull request open", cls: "warn", sentence: "Sentinel opened a pull request with a tested code fix. A person has to review and merge it.", worked: `${passed} The live service changes only after a person merges and releases it.` }
    default:
      return null
  }
}

/** The status badge, except where the phase or the code fix knows better than the status. */
export function phaseBadge(inc: Pick<Incident, "status" | "summary">, phase: FixPhase, fix: CodeFix | null = null): { label: string; cls: string } {
  if (phase === "running") return { label: "Fix running", cls: "sel" }
  if (phase === "stopped") return { label: "Stopped early", cls: "warn" }
  if (phase === "expired" && inc.status !== "resolved") return { label: "Approval expired", cls: "warn" }
  if (fix && inc.status === "investigated") return { label: fix.label, cls: fix.cls }
  return statusBadge(inc.status, inc.summary)
}

export function accountSentence(inc: Pick<Incident, "title" | "status" | "summary">, report: ActReport | null, phase: FixPhase, fix: CodeFix | null = null): string {
  const name = incidentName(inc.title)
  const service = incidentService(inc.title)
  const about = service ? `${name} on ${service}` : name
  const done = changesMade(report).map((a) => actionText(a, "done"))
  const planned = (report?.action_reports ?? []).map((a) => actionText(a, "todo"))
  const verdict = report?.verification?.status?.toUpperCase()

  if (phase === "waiting" && inc.status !== "resolved") {
    return planned.length
      ? `Sentinel wants to ${joined(planned)} and is waiting for a person to approve it.`
      : "Sentinel has a fix ready and is waiting for a person to approve it."
  }
  if (phase === "expired") {
    return `Sentinel wanted to ${planned.length ? joined(planned) : "run a fix"}, but nobody approved it in time, so it changed nothing. The incident is ${inc.status === "resolved" ? "now closed" : "still open"}.`
  }
  if (phase === "running" || inc.status === "remediation_in_progress") {
    return planned.length ? `Sentinel is applying the fix: ${joined(planned)}.` : "Sentinel is applying the fix."
  }
  if (phase === "stopped") {
    return done.length
      ? `Sentinel ${joined(done)}, then was stopped before it finished investigating again. The incident is still open.`
      : "Sentinel was stopped before it finished investigating, and it changed nothing. The incident is still open."
  }
  if (inc.status === "investigating") return `Sentinel is investigating: ${about}.`
  if (done.length) {
    const did = `Sentinel ${joined(done)}`
    if (verdict === "RESOLVED") {
      return inc.status === "pending_acknowledgment"
        ? `${did} and the recovery check passed. A person still has to acknowledge it.`
        : `${did} and the recovery check passed.`
    }
    if (verdict === "FAILED") return `${did}, but the problem did not clear.`
    return `${did}, but recovery was not confirmed.`
  }
  if (askedForPerson(report)) {
    return inc.status === "resolved"
      ? "Sentinel changed nothing and asked a person to step in. The incident is now closed."
      : "Sentinel changed nothing and asked a person to step in."
  }
  if (inc.status === "remediation_failed") return "The fix failed and the problem has not cleared."
  if (inc.status === "verification_unknown") return "A fix ran, but recovery was not confirmed."
  if (inc.status === "pending_acknowledgment") return "The fix was verified. A person still has to acknowledge it."
  if (inc.status === "investigated") return fix?.sentence ?? "Sentinel investigated and changed nothing."
  if (inc.status === "resolved" && fix?.label === "Pull request open") {
    return "Sentinel opened a pull request with a tested code fix. The incident is now closed."
  }
  // The approved fix may well have run, so "no change" would be a guess.
  if (phase === "unreported") {
    return `Closed before Sentinel recorded the result of the approved fix${planned.length ? `: ${joined(planned)}` : ""}.`
  }
  if (inc.status === "resolved") {
    return report ? "Resolved, with no change made by Sentinel." : "Resolved. There is no record here of what fixed it."
  }
  const badge = statusBadge(inc.status, inc.summary).label
  if (badge !== "Open") return `${badge}. The incident is still open.`
  return `${about} is open.`
}

/** What the summary says where there is no answer: "not yet" while the agent works, "none" once it stopped. */
export function unanswered(status: Incident["status"], phase: FixPhase = null, codeFix: CodeFix | null = null): { cause: string; fix: string; worked: string } {
  if (phase === "unreported") {
    return {
      cause: "The agent has not named a cause.",
      fix: "A fix was approved, but its result is not recorded.",
      worked: "The incident was closed before Sentinel recorded its recovery check.",
    }
  }
  if (phase === "stopped") {
    return {
      cause: "The agent was stopped before it named a cause.",
      fix: "Nothing was changed.",
      worked: "Nothing ran, so there is nothing to check.",
    }
  }
  if (phase === "expired") {
    return {
      cause: "The agent has not named a cause.",
      fix: "A fix was ready, but nobody approved it in time.",
      worked: "Nothing ran, so there is nothing to check.",
    }
  }
  if (phase) {
    return {
      cause: "The agent has not named a cause.",
      fix: phase === "running" ? "The approved fix is running." : "A fix is ready and waiting for approval.",
      worked: phase === "running"
        ? "The fix is running. Sentinel checks for recovery straight after it."
        : "Nothing has run yet, so there is nothing to check.",
    }
  }
  if (status === "investigating") {
    return {
      cause: "The agent is still looking for the cause.",
      fix: "Nothing has been changed so far.",
      worked: "There is no fix to check yet.",
    }
  }
  return {
    cause: "The agent has not named a cause.",
    fix: "No change was made.",
    worked: codeFix?.worked ?? "Nothing ran, so there is nothing to check.",
  }
}

export type Who = "agent" | "person" | "wait" | "check" | "running"

export interface Span { who: Who; label: string; ms: number }

/** Alert to resolution, split where the record says one part ended. */
export function accountSpans(
  inc: Pick<Incident, "created_at" | "resolved_at">,
  events: readonly TimelineEventLite[],
  approvals: readonly ApprovalRecord[] | null,
  nowMs: number,
): Span[] {
  const ms = (iso?: string | null) => (iso ? new Date(iso).getTime() : NaN)
  const start = ms(inc.created_at)
  const end = inc.resolved_at ? ms(inc.resolved_at) : nowMs
  const open = !inc.resolved_at
  if (Number.isNaN(start) || !(end > start)) return []

  const at = (type: string, after = start) =>
    events.filter((e) => e.event_type === type).map((e) => ms(e.created_at)).find((t) => t >= after && t <= end)
  const asked = at("approval")
  const reported = asked ?? at("act") ?? at("summary")
  const spans: Span[] = []
  const push = (who: Who, label: string, from: number, to: number) => {
    if (to > from) spans.push({ who, label, ms: to - from })
  }

  if (reported === undefined) {
    push(open ? "running" : "agent", open ? "Investigating" : "Until it closed, with no report", start, end)
    return spans
  }
  push("agent", "Investigating", start, reported)
  let cursor = reported
  if (asked !== undefined) {
    const decision = (approvals ?? [])
      .map((a) => ({ t: ms(a.decided_at), by: a.decided_by }))
      .filter((d) => d.t >= asked && d.t <= end)
      .sort((a, b) => a.t - b.t)[0]
    if (!decision) {
      const acted = at("act", asked)
      if (acted === undefined) {
        push("person", open ? "Waiting for a person" : "After asking for approval", asked, end)
        return spans
      }
      push("wait", "Approval and fix, decision time not recorded", asked, acted)
      cursor = acted
    } else {
      push(decision.by === "human" ? "person" : "wait", decision.by === "harness" ? "Waiting for the test harness to approve" : "Waiting for approval", asked, decision.t)
      const acted = at("act", decision.t)
      if (acted === undefined) {
        push(open ? "running" : "check", open ? "Fixing and checking" : "After the decision", decision.t, end)
        return spans
      }
      push("check", "Fixing and checking recovery", decision.t, acted)
      cursor = acted
    }
  }
  if (end - cursor > 5000) push("wait", open ? "Since the last step" : "Until it was closed", cursor, end)
  return spans
}

export function totalText(inc: Pick<Incident, "created_at" | "resolved_at">, nowMs: number): string {
  const start = new Date(inc.created_at).getTime()
  if (inc.resolved_at) return `Resolved in ${fmtSpan(new Date(inc.resolved_at).getTime() - start)}`
  return `Open for ${fmtSpan(nowMs - start)}`
}
