// An agent run in words: how it ended, what happened in order, and what was
// different between two of them. Read only from recorded facts.

import { type OutcomeLite, askedForPerson } from "./account.ts"
import { fmtSpan, fmtTimeUTC, runSubject } from "./console.ts"
import { didText, reportParts, sentences } from "./plain.ts"
import { plainText } from "./markdown.ts"

export type RunState =
  | "queued" | "running" | "waiting_approval" | "applying" | "fixed" | "fix_failed" | "fix_unconfirmed" | "nothing_ran"
  | "declined" | "approval_expired" | "withdrawn" | "handed_over" | "no_fix" | "stopped" | "error"
  | "code_fix_running" | "code_fix_ended" | "pull_request"

export interface RunOutcome extends OutcomeLite {
  state: RunState
  stopped_by?: string | null
  approval?: { status: string; decided_by?: string | null; asked_at?: string | null; decided_at?: string | null; expires_at?: string | null } | null
  acted_at?: string | null
  alert_cleared?: boolean
}

export interface Run {
  id: string
  job_type: string
  status: string
  payload: string | null
  result: string | null
  logs: string | null
  created_at: string
  started_at: string | null
  completed_at: string | null
  last_error: string | null
  /** Missing from a server older than this page. */
  outcome?: RunOutcome | null
}

export type Group = "completed" | "cancelled" | "pending" | "active" | "other"

const BADGE: Record<RunState, [label: string, cls: string, group: Group]> = {
  queued: ["Queued", "neutral", "active"],
  running: ["Investigating", "sel", "active"],
  applying: ["Applying the fix", "sel", "active"],
  waiting_approval: ["Pending approval", "person", "pending"],
  fixed: ["Completed", "ok", "completed"],
  fix_failed: ["Completed, fix failed", "crit", "completed"],
  fix_unconfirmed: ["Completed, not confirmed", "warn", "completed"],
  nothing_ran: ["Completed, nothing changed", "warn", "completed"],
  declined: ["Cancelled", "neutral", "cancelled"],
  approval_expired: ["No answer in time", "warn", "other"],
  withdrawn: ["Closed before an answer", "neutral", "other"],
  handed_over: ["Handed to on-call", "person", "other"],
  no_fix: ["Report only", "neutral", "other"],
  stopped: ["Stopped early", "neutral", "other"],
  error: ["Agent error", "crit", "other"],
  code_fix_running: ["Working on a code fix", "sel", "active"],
  code_fix_ended: ["Completed, no pull request", "warn", "completed"],
  pull_request: ["Pull request opened", "ok", "completed"],
}

export function runBadge(run: Pick<Run, "status" | "outcome">): { label: string; cls: string; group: Group } {
  const known = run.outcome && BADGE[run.outcome.state]
  if (known) return { label: known[0], cls: known[1], group: known[2] }
  // Without an outcome all that is known is that the process ended.
  if (run.status === "pending") return { label: "Queued", cls: "neutral", group: "active" }
  if (run.status === "running") return { label: "Investigating", cls: "sel", group: "active" }
  if (run.status === "cancelled") return { label: "Stopped early", cls: "neutral", group: "other" }
  if (run.status === "failed" || run.status === "dead_letter") return { label: "Agent error", cls: "crit", group: "other" }
  return { label: "Ended", cls: "neutral", group: "other" }
}

/** Still able to change without a new alert. */
export const unsettled = (run: Pick<Run, "status" | "outcome">) => ["active", "pending"].includes(runBadge(run).group)

const STOPPED: Record<string, string> = {
  harness: "The benchmark closed the incident before the agent finished.",
  incident_closed: "The incident was closed before the agent finished.",
  already_closed: "The incident was already over, so the agent did not start.",
  alert_cleared: "The alert cleared before the agent finished.",
  person: "Someone stopped the agent before it finished.",
}

interface Result {
  error?: unknown
  summary?: unknown
  model_accounting?: { calls?: number | null; cost_usd?: number | null; cost_bound?: string | null; tokens?: { total?: number | null } | null; latency_ms?: number | null } | null
  trace_completeness?: { span_counts?: Record<string, number> | null; error_spans?: number | null } | null
}

function resultOf(run: Pick<Run, "result">): Result {
  try {
    const r: unknown = JSON.parse(run.result ?? "")
    return r && typeof r === "object" ? (r as Result) : {}
  } catch {
    return {}
  }
}

/** Why the agent itself broke, without the raw record. */
export function errorText(run: Pick<Run, "result" | "last_error">): string {
  const raw = String(resultOf(run).error ?? run.last_error ?? "").trim()
  if (/no model is set up/i.test(raw)) return "No model is set up for this cluster, so the agent could not start. An admin can choose one in Settings."
  if (/spend is halted/i.test(raw)) return "Spending on the model had been paused, so the agent could not go on."
  if (/spend|budget/i.test(raw) && /cap|limit|exceed/i.test(raw)) return "The spending limit was reached, so the agent could not go on."
  if (/time[d ]*\s?out/i.test(raw)) return "The agent ran out of time."
  return "The agent broke down before it finished. The error is under Technical details."
}

export const rawError = (run: Pick<Run, "result" | "last_error">) => run.last_error || String(resultOf(run).error ?? "") || null

/** How the run ended, in a sentence. */
export function runSentence(run: Run): string {
  const o = run.outcome
  if (!o) return runBadge(run).group === "active" ? "The agent is working on it." : "This server does not say how the run ended."
  const did = didText(o)
  const until = o.approval?.expires_at ? ` by ${fmtTimeUTC(o.approval.expires_at).slice(0, 5)} UTC` : ""
  switch (o.state) {
    case "queued": return "Waiting for the agent to start."
    case "running": return "The agent is looking into it."
    case "waiting_approval": return `The agent has a fix ready. It runs only if someone replies “approve fix” in Slack${until}.`
    case "applying": return "The fix was approved and the agent is applying it."
    case "fixed": return `The agent ${did}, and it recovered.`
    case "fix_failed": return did ? `The agent ${did}, but that did not fix it.` : "The fix was approved, but it could not be carried out."
    case "fix_unconfirmed": return did ? `The agent ${did}, but recovery was not confirmed.` : "The fix was approved, but its result was not recorded."
    case "nothing_ran": return "The fix was approved, but it changed nothing."
    case "declined": return "The on-call person cancelled the fix. Nothing was changed."
    case "approval_expired": return `Nobody answered${until}, so the fix was not run.`
    case "withdrawn": return "The incident was closed before anyone answered, so the fix was not run."
    case "handed_over": return "The agent changed nothing and asked a person to step in."
    case "no_fix": return askedForPerson(o) ? "The agent asked a person to step in." : "The agent reported what it found and proposed no fix."
    case "stopped": return STOPPED[o.stopped_by ?? ""] ?? "The agent was stopped before it finished."
    case "error": return errorText(run)
    case "code_fix_running": return "The agent is working on a code fix. If it needs an answer, it asks in Slack."
    case "code_fix_ended": return "The agent’s code fix ended without a pull request."
    case "pull_request": return "The agent opened a pull request with a tested code fix. A person has to review and merge it."
  }
}

/** The cause as the agent's own report opens, first sentence only. */
export function causeLine(run: Pick<Run, "result">): string | null {
  const { summary } = resultOf(run)
  if (typeof summary !== "string") return null
  const short = reportParts(summary)?.short
  return short ? sentences(plainText(short))[0] ?? null : null
}

const span = (a: string, b: string) => fmtSpan(Date.parse(b) - Date.parse(a))

/** What happened, oldest first. Only moments that carry a recorded time. */
export function runStory(run: Run): { at: string; text: string }[] {
  const o = run.outcome
  const a = o?.approval
  const out = [{ at: run.created_at, text: `The alert “${runSubject(run).name}” came in.` }]
  const started = o?.stopped_by !== "already_closed"
  if (started && run.started_at && Date.parse(run.started_at) - Date.parse(run.created_at) > 10_000) {
    out.push({ at: run.started_at, text: "The agent started." })
  }
  const took = run.started_at && run.completed_at ? ` after ${span(run.started_at, run.completed_at)}` : ""
  if (run.completed_at && run.started_at) {
    out.push({
      at: run.completed_at,
      text: !started ? "The incident was already over, so the agent did not start."
        : o?.state === "stopped" ? `The agent was stopped${took}.`
        : o?.state === "error" ? `The agent broke down${took}.`
        : a ? `The agent finished investigating${took} and asked in Slack to ${o?.state === "pull_request" || o?.state === "code_fix_ended" ? "test its code fix" : "run its fix"}.`
        : `The agent finished investigating${took}.`,
    })
  }
  if (a?.decided_at && (a.status === "approved" || a.status === "rejected")) {
    const yes = a.status === "approved"
    const who = a.decided_by === "harness" ? "The benchmark" : a.decided_by === "human" ? "A person" : null
    const did = yes ? "approved" : "cancelled"
    out.push({ at: a.decided_at, text: who ? `${who} ${did} the fix.` : `The fix was ${did}. Who did it was not recorded.` })
  } else if (a && o?.state === "approval_expired" && a.expires_at) {
    out.push({ at: a.expires_at, text: "Nobody had answered, so the offer ended." })
  }
  if (o?.acted_at) {
    const did = didText(o)
    const verdict = o.verification?.status?.toUpperCase()
    const check = verdict === "RESOLVED" ? " A check afterwards found it had recovered."
      : verdict === "FAILED" ? " A check afterwards found it had not recovered."
      : verdict ? " A check afterwards could not tell whether it had recovered." : ""
    if (o.state === "pull_request") out.push({ at: o.acted_at, text: "The agent opened a pull request with its tested code fix." })
    else if (did) out.push({ at: o.acted_at, text: `The agent ${did}.${check}` })
    else if (askedForPerson(o)) out.push({ at: o.acted_at, text: "The agent asked a person to step in." })
  }
  // Array.sort is stable, so moments in the same second keep this order.
  return out.sort((x, y) => Math.floor(Date.parse(x.at) / 1000) - Math.floor(Date.parse(y.at) / 1000))
}

const STEP: Record<string, string> = {
  prepare: "Read the alert and past incidents",
  infra_prescan: "Took a first look at the cluster",
  supervisor: "Supervisor decided what to check",
  metrics_agent: "Checked metrics",
  logs_agent: "Checked logs",
  kubernetes_agent: "Checked Kubernetes",
  github_agent: "Checked code changes",
  runbooks_agent: "Looked up runbooks",
  investigation_swarm: "Specialists checked their sources",
  evidence_team: "Specialists checked their sources",
  reflector: "Worked out the cause",
  planner: "Planned the fix",
  aggregate: "Wrote the report",
  approval_prepare: "Prepared the approval request",
  policy_gate: "Checked the fix against policy",
  act_gate: "Acted, or handed over to a person",
}

/** The run's log as steps. Each line is written when its step ends, so a step
 *  lasted since the line before. Bookkeeping steps with no name here are added
 *  to nothing and shown nowhere; the full log is still there to read. */
export function runSteps(run: Pick<Run, "logs" | "started_at">): { text: string; ms: number }[] {
  const out: { text: string; ms: number }[] = []
  let last: number | null = run.started_at ? secondsOf(run.started_at.slice(11, 19)) : null
  for (const line of (run.logs ?? "").split("\n")) {
    const m = /^\[(\d\d:\d\d:\d\d)\]\s+\S+\s+(AGENT_)?([A-Z_]+):/.exec(line)
    if (!m) continue
    const at = secondsOf(m[1])
    // The log has the time of day only, so a run may pass midnight.
    const ms = last === null ? 0 : ((at - last + 86400) % 86400) * 1000
    last = at
    const text = STEP[m[3] === "INVESTIGATION" ? "evidence_team" : m[3].toLowerCase()]
    if (!text) continue
    if (out.length && out[out.length - 1].text === text) out[out.length - 1].ms += ms
    else out.push({ text, ms })
  }
  // Under a second is a hand-off, not work.
  return out.filter((s) => s.ms > 0)
}

const secondsOf = (hms: string) => hms.split(":").reduce((t, x) => t * 60 + Number(x), 0)

export interface LangfuseFigures {
  state: string
  partial?: boolean
  traces: { model_calls: number; tool_calls: number; errors: number; tokens: number; cost_usd: number | null }[]
}

export interface Effort { calls: number | null; tools: number | null; errors: number | null; tokens: number | null; cost: number | null; minimum: boolean }

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null)

/** What the run used, from its own record. */
export function ownEffort(run: Pick<Run, "result">): Effort {
  const { model_accounting: m, trace_completeness: t } = resultOf(run)
  return {
    calls: num(m?.calls), tools: num(t?.span_counts?.tool), errors: num(t?.error_spans),
    tokens: num(m?.tokens?.total), cost: num(m?.cost_usd), minimum: m?.cost_bound === "lower_bound",
  }
}

/** What the run used, as Langfuse recorded it. Null unless it holds the run. */
export function langfuseEffort(l: LangfuseFigures | null): Effort | null {
  if (l?.state !== "ready") return null
  const sum = (k: "model_calls" | "tool_calls" | "errors" | "tokens") => l.traces.reduce((n, t) => n + t[k], 0)
  const costs = l.traces.map((t) => t.cost_usd).filter((c): c is number => c !== null)
  return {
    calls: sum("model_calls"), tools: sum("tool_calls"), errors: sum("errors"), tokens: sum("tokens"),
    cost: costs.length ? costs.reduce((a, b) => a + b, 0) : null, minimum: !!l.partial,
  }
}

export interface Difference { path: string; left: unknown; right: unknown }
export interface Change { what: string; left: string; right: string }

const AGENT: Record<string, string> = {
  github_agent: "GitHub", kubernetes_agent: "Kubernetes", logs_agent: "Logs", metrics_agent: "Metrics", runbooks_agent: "Runbooks",
}
const RUNTIME: Record<string, string> = {
  ablation_experiment: "Run as part of a benchmark",
  ablation_arm: "Benchmark variant",
  learned_memory_writes: "May save what it learned",
  executor_live: "Fixes are really carried out",
  act_phase_enabled: "May carry out fixes",
  model_router_enabled: "Picks a model per task",
  model_router_backend: "Model gateway",
  checkpointer_backend: "Where a paused run is kept",
}
const words = (s: string) => s.charAt(0).toUpperCase() + s.slice(1).replace(/[_.]+/g, " ")
const value = (v: unknown): string =>
  v === null || v === undefined || v === "" ? "Not set"
    : v === true || v === "true" ? "Yes" : v === false || v === "false" ? "No"
    : typeof v === "string" ? v : JSON.stringify(v)

/** Differs between any two runs, so it says nothing about these two. */
const ALWAYS = /^(tools\.io_reference|trace|run)\b/

interface Tool { name?: string; description_sha256?: string; schema_sha256?: string }
const toolsOf = (m: unknown) => {
  const list = (m as { tools?: { schemas?: Tool[] } } | null)?.tools?.schemas
  return new Map((Array.isArray(list) ? list : []).map((t) => [t.name ?? "", `${t.description_sha256}${t.schema_sha256}`]))
}

/** The settings two runs did not share, one row for each thing a person would name.
 *  Tools are matched by name: by position, one added tool makes all differ. */
export function settingChanges(diffs: Difference[], left: unknown, right: unknown): Change[] {
  const rows: Change[] = []
  const prompts = new Set<string>()
  let tools = false
  let workflow = false
  let builds = 0
  for (const { path, left: l, right: r } of diffs) {
    let m: RegExpExecArray | null
    if (ALWAYS.test(path)) continue
    if (path === "provenance.code_sha") rows.push({ what: "Sentinel version", left: value(l).slice(0, 7), right: value(r).slice(0, 7) })
    else if (path.startsWith("provenance.images")) builds++
    else if (path.startsWith("provenance.graph")) workflow = true
    else if ((m = /^provenance\.prompts\.files\.(.+)\.(sha256|bytes)$/.exec(path))) {
      const name = m[1].replace(/_prompt$/, "")
      prompts.add(AGENT[name] ?? words(name))
    } else if (path.startsWith("provenance.prompts")) continue
    else if (path.startsWith("tools.")) tools = true
    else if ((m = /^models\.routes\[\d+\]\.(.+)$/.exec(path))) {
      if (m[1] === "model_id" || m[1] === "temperature" || m[1] === "max_tokens" || m[1] === "reasoning_effort") rows.push({ what: `Model ${words(m[1] === "model_id" ? "used" : m[1]).toLowerCase()}`, left: value(l), right: value(r) })
    } else {
      const key = path.replace(/^(runtime|tenant|models)\./, "")
      rows.push({ what: RUNTIME[key] ?? words(key), left: value(l), right: value(r) })
    }
  }
  if (prompts.size) rows.push({ what: "Instructions to the agents", left: "", right: `Changed for ${[...prompts].join(", ")}` })
  if (workflow) rows.push({ what: "Order of the agent's steps", left: "", right: "Changed" })
  if (tools) {
    const a = toolsOf(left), b = toolsOf(right)
    const onlyA = [...a.keys()].filter((k) => !b.has(k)), onlyB = [...b.keys()].filter((k) => !a.has(k))
    const edited = [...a.keys()].filter((k) => b.has(k) && a.get(k) !== b.get(k))
    if (onlyA.length || onlyB.length) rows.push({ what: "Tools only one run had", left: onlyA.join(", ") || "None", right: onlyB.join(", ") || "None" })
    if (edited.length) rows.push({ what: "Tools described differently", left: "", right: edited.join(", ") })
  }
  // New builds always come with a new version; say so only when they did not.
  if (builds && !rows.some((r) => r.what === "Sentinel version")) rows.push({ what: "Service builds", left: "", right: "Changed" })
  return rows
}
