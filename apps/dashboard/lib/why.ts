/**
 * "Why this happened": the incident page's account of each decision, its
 * approval, the recovery probe and the run, derived from what /status,
 * /approvals, /agent-metrics and the cluster's job list already return.
 *
 * Every field is either a value or the reason it is absent. The panel prints
 * the reason, so a field the backend did not record reads as "not recorded,
 * because ..." and never as blank or as a reassuring default.
 *
 * Pure and free of React and path aliases, so `node --test` runs it as is.
 */

import { type Severity, sev } from "./console.ts"

/** A value, or why there is none. */
export type Field<T> = { value: T } | { missing: string }

export function isMissing<T>(f: Field<T>): f is { missing: string } {
  return "missing" in f
}

// ---------------------------------------------------------------------------
// Inputs, as the backend serializes them. Every field is optional: older runs,
// failed runs and partial state all reach the browser.
// ---------------------------------------------------------------------------

/** One entry of `act_report.action_reports` (act_phase.run_act_phase). */
export interface ActionReport {
  action_type?: string
  target?: string
  namespace?: string
  parameters?: Record<string, unknown> | null
  decision?: string
  reversibility?: string
  reason?: string
  confidence_calibrated?: boolean
  calibrated_action_probability?: number | null
  minimum_autonomy_probability?: number | null
  command?: string
  rollback_command?: string
}

export interface Verification {
  status?: string
  original_value?: number | null
  current_value?: number | null
  threshold?: number | null
  improvement_pct?: number | null
  detail?: string
  promql?: string
  signal?: string
  alert_name?: string
  /** The error-rate fallback's reading from before the write
   * (act_phase.reading_before_write), or why none was taken. */
  original_reading?: { value?: number | null; taken_at?: string | null; promql?: string; not_taken?: string }
}

export interface LiveResult {
  action_type?: string
  target?: string
  status?: string
  command?: string
  detail?: string
}

/** `ActReport.to_dict()` plus what the live act node adds to it. */
export interface ActReport {
  severity?: string
  policy_severity?: string | null
  severity_rationale?: string
  /** One entry per severity input: {field, value, source, observed_at, unknown}. */
  severity_evidence?: unknown
  /** {skill, memory, runbook}, each {outcome, reason, reference}. */
  learning_outcomes?: unknown
  plan_present?: boolean
  aggregate_decision?: string | null
  action_reports?: ActionReport[]
  executed?: ActionReport[]
  summary?: string
  unknown_telemetry?: boolean
  confidence_status?: string
  raw_action_confidence?: number | null
  calibrated_action_probability?: number | null
  minimum_autonomy_probability?: number | null
  calibration_artifact_version?: string | null
  autonomy_blocked_reason?: string | null
  planning_failed?: string | null
  runbook_gap?: string | null
  live_results?: LiveResult[]
  verification?: Verification
  verification_error_type?: string
  remediation_halted?: { reason?: string; source?: string }
  live_error?: string
  /** Set by act_gate only when the approval's hash equals the one it
   * recomputed from the plan it was about to run (graph_builder.py). */
  approval?: { status?: string; approval_request_id?: string; action_hash?: string }
}

/** One record of `metadata.write_preconditions` or `metadata.rollback_bindings`. */
export interface BindingRecord {
  action_index?: number
  tool?: string
  bound?: boolean
  reason?: string
}

export interface ModelAccounting {
  complete?: boolean
  completeness_reasons?: string[]
  calls?: number
  cost_usd?: number | null
  cost_sources?: string[]
  tokens?: Tokens | null
  unfinished_calls?: number
  cost_bound?: string
  fallbacks?: { call_id?: string; from?: string; to_provider?: string; to_model?: string }[]
}

export interface Tokens {
  input?: number
  output?: number
  total?: number
  cache_read?: number
  cache_creation?: number
}

export interface TraceCompleteness {
  complete?: boolean
  completeness_reasons?: string[]
  root_trace_id?: string | null
  spans?: number
  error_spans?: number
  cost_complete?: boolean
  cost_usd?: number | null
  cost_bound?: string
  cost_sources?: string[]
  unfinished_model_calls?: number
  tokens?: Tokens | null
}

export interface SpendLedger {
  available?: boolean
  error?: string
  incident_spent_usd?: number | null
  incident_calls?: number | null
  basis?: string
}

/** Where /agent-metrics took the run's cost and trace summary from. */
export interface EvidenceSource {
  /** `live_recorder`: this API process's in-memory recorders. `job_record`:
   * the summary the run saved on its job row. `none`: neither holds one. */
  kind?: string
  root_trace_id?: string
  job_id?: string
  job_status?: string
  /** `result` (finished, or paused for approval) or `last_error` (failed). */
  column?: string
  created_at?: string | null
  completed_at?: string | null
  accounting_scope?: string | null
  resumed_after_approval?: boolean
  newer_jobs_without_record?: number
}

export interface AgentMetrics {
  nodes: Record<string, { runs: number; errors: number; total_ms: number; avg_ms: number }>
  total_runs: number
  total_errors: number
  total_ms: number
  model_accounting?: ModelAccounting
  trace_completeness?: TraceCompleteness
  evidence_source?: EvidenceSource
  /** The half after approval, when a restart split the run's accounting there. */
  after_approval?: { model_accounting?: ModelAccounting | null; trace_completeness?: TraceCompleteness | null }
  spend_ledger?: SpendLedger
}

export interface RunManifest {
  manifest_sha256: string
  comparable: boolean
  non_comparable_reasons: string[]
  manifest: Record<string, unknown>
  root_trace_id?: string
  created_at?: string
}

export interface JobLite {
  id: string
  incident_id: string | null
  created_at: string
  run_manifest: RunManifest | null
}

// ---------------------------------------------------------------------------
// Formatting
// ---------------------------------------------------------------------------

function num(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v)
}

function text(v: unknown): string {
  return typeof v === "string" ? v.trim() : ""
}

/** Up to four significant digits, without trailing zeros or exponent noise. */
export function fmtNum(n: number): string {
  if (Number.isInteger(n)) return String(n)
  return String(Number(n.toPrecision(4)))
}

export function fmtUsd(n: number): string {
  return `$${n.toFixed(n < 1 ? 4 : 2)}`
}

function fmtInt(n: number): string {
  return Math.round(n).toLocaleString("en-US")
}

// ---------------------------------------------------------------------------
// Which act report to explain
// ---------------------------------------------------------------------------

export interface GraphStatusLite {
  status?: string
  error?: string
  /** Nodes the graph runs next; empty once it has finished. */
  next?: string[] | null
  /** The checkpoint. Every writer keeps the act report under `metadata`
   * (graph_builder.py: approval_prepare, then act_gate), never at the top. */
  values?: ({ metadata?: ({ act_report?: ActReport } & Record<string, unknown>) | null } & Record<string, unknown>) | null
}

/** One incident timeline event, as far as the panel reads it. */
export interface TimelineEventLite {
  event_type?: string | null
  title?: string | null
  content?: string | null
  created_at?: string | null
  payload?: unknown
}

/**
 * The two act reports the timeline can hold. The `act` event is posted by the
 * act step after its write and probe, before the checkpoint is saved, so it is
 * never older than graph state. The `approval` event carries the plan as
 * proposed, before anything ran; it is posted only when a plan needs approval.
 */
export interface TimelineReports {
  act: ActReport | null
  approval: ActReport | null
}

/** `events` in timeline order, oldest first, as `/transcript` returns them. */
export function timelineReports(events: readonly TimelineEventLite[]): TimelineReports {
  const latest = (type: string): [ActReport | null, number] => {
    for (let i = events.length - 1; i >= 0; i--) {
      const e = events[i]
      if (e.event_type !== type) continue
      const p = e.payload as { act_report?: unknown } | null | undefined
      if (p && typeof p.act_report === "object" && p.act_report) return [p.act_report as ActReport, i]
    }
    return [null, -1]
  }
  const [act, actAt] = latest("act")
  const [approval, approvalAt] = latest("approval")
  // A plan posted after the last act event belongs to a later run on the same
  // incident, so that act event no longer says what this run did.
  return { act: approvalAt > actAt ? null : act, approval }
}

/** `act`: what the act step reported after it ran. `proposal`: the plan before
 * anything ran. `unconfirmed`: graph state's copy, which cannot show which. */
export type ReportStage = "act" | "proposal" | "unconfirmed"

export interface ReportSource {
  report: ActReport
  stage: ReportStage
  source: string
  metadata: Record<string, unknown> | null
}

/**
 * Which act report to explain, and what it is a record of.
 *
 * 1. The timeline's `act` event: the act step's own report, written after the
 *    write and its probe. The checkpoint copy is the same object, saved later,
 *    so the binding metadata still comes from graph state when it is there.
 * 2. Graph state's copy, labelled by where the run stands. approval_prepare
 *    writes it first; act_gate replaces it, or leaves it if it fails.
 * 3. The `approval` event's plan, when graph state is gone.
 */
export function reportSource(
  status: GraphStatusLite | null,
  statusError: string | null,
  timeline: TimelineReports,
): Field<ReportSource> {
  const metadata = status?.values?.metadata
  const liveMetadata = metadata && typeof metadata === "object" ? (metadata as Record<string, unknown>) : null
  if (timeline.act) {
    return {
      value: {
        report: timeline.act,
        stage: "act",
        source: liveMetadata ? "the act step's record (timeline), bindings from live graph state" : "the act step's record (timeline)",
        metadata: liveMetadata,
      },
    }
  }
  const live = metadata?.act_report
  if (live && typeof live === "object") {
    const next = Array.isArray(status?.next) ? status.next : []
    if (status?.status === "WAITING_APPROVAL") {
      return {
        value: {
          report: live,
          stage: "proposal",
          source: "live graph state: the plan as it was put up for approval, before any result",
          metadata: liveMetadata,
        },
      }
    }
    if (next.includes("act_gate")) {
      return {
        value: {
          report: live,
          stage: "proposal",
          source: "live graph state: the plan as proposed; the act step is running",
          metadata: liveMetadata,
        },
      }
    }
    return {
      value: {
        report: live,
        stage: "unconfirmed",
        source:
          "live graph state; the act step left no timeline record, so this may be the plan as proposed rather than what ran",
        metadata: liveMetadata,
      },
    }
  }
  if (timeline.approval) {
    return {
      value: {
        report: timeline.approval,
        stage: "proposal",
        source: "the approval request (timeline): the plan as it was put up for approval, before any result",
        metadata: null,
      },
    }
  }
  let graph: string
  if (statusError) graph = `/status failed: ${statusError}`
  else if (!status) graph = "/status has not answered yet"
  else if (status.status === "NOT_STARTED") graph = `there is no graph state for this incident${status.error ? ` (${status.error})` : ""}`
  else if (status.status === "UNKNOWN") graph = "the graph state is empty"
  else graph = "the run has not reached the act step, or stopped before it"
  return { missing: `No decisions to explain yet: ${graph}, and the timeline has no act or approval event.` }
}

// ---------------------------------------------------------------------------
// Per-action decisions
// ---------------------------------------------------------------------------

export const DECISION_LABEL: Record<string, { label: string; tone: string }> = {
  autonomous: { label: "ran on its own", tone: "ok" },
  // The rule, not the state: it reads the same before and after the answer.
  requires_approval: { label: "only with a person’s approval", tone: "warn" },
  blocked: { label: "blocked", tone: "crit" },
}

export const REVERSIBILITY_LABEL: Record<string, string> = {
  reversible: "reversible: trivially undone",
  risky: "risky: undoable only with a plan",
  irreversible: "irreversible: cannot be safely undone",
  read_only: "read only: changes nothing",
}

export interface Probability {
  probability: number
  threshold: number
  meets: boolean
}

export type Binding =
  | { state: "bound"; kind: string; facts: [string, string][] }
  | { state: "unbound"; reason: string }
  | { state: "none"; note: string }

export interface ActionWhy {
  index: number
  actionType: string
  target: string
  namespace: string
  decision: Field<{ raw: string; label: string; tone: string }>
  reason: Field<string>
  probability: Field<Probability>
  reversibility: Field<string>
  binding: Binding
  command?: string
}

const NO_BINDING_NOTE =
  "No binding recorded. Only writes carry one (rollback, restart, resource or env patch, " +
  "scale, pod recreation), and the executor refuses a write that has none."

function shortHash(v: unknown): string {
  const s = text(v)
  return s.length > 12 ? s.slice(0, 12) : s
}

function revision(v: unknown): string {
  return v === null || v === undefined || v === "" ? "" : ` (rev ${String(v)})`
}

function images(v: unknown): string {
  if (!v || typeof v !== "object") return ""
  return Object.entries(v as Record<string, unknown>)
    .map(([c, img]) => `${c}=${String(img)}`)
    .join(", ")
}

function kv(v: unknown): string {
  if (!v || typeof v !== "object") return ""
  return Object.entries(v as Record<string, unknown>)
    .map(([k, x]) => `${k}=${x === null || x === undefined ? "unset" : String(x)}`)
    .join(", ")
}

/** Read one binding object (`rollback_binding` or `precondition`) from an action's parameters. */
function bindingFromParams(key: string, raw: unknown): Binding | null {
  if (!raw || typeof raw !== "object") return null
  const b = raw as Record<string, unknown>
  const unbound = text(b.unbound_reason)
  if (unbound) return { state: "unbound", reason: unbound }
  const facts: [string, string][] = []
  const push = (k: string, v: string) => {
    if (v) facts.push([k, v])
  }
  const ns = text(b.namespace)
  let kind = "write"
  if (key === "rollback_binding") {
    kind = "rollback"
    push("deployment", `${text(b.deployment)}${ns ? ` -n ${ns}` : ""}`)
    push("must still be on", `${shortHash(b.expected_template_hash)}${revision(b.expected_revision)}`)
    push("rolls back to", `${shortHash(b.to_template_hash)}${revision(b.to_revision)}`)
    push("image now", images(b.expected_images))
    push("image after", images(b.to_images))
  } else if (b.expected_uid !== undefined) {
    kind = "pod"
    const owner = (b.owner ?? {}) as Record<string, unknown>
    push("pod", `${text(b.pod)}${ns ? ` -n ${ns}` : ""}`)
    push("must still be pod ID", text(b.expected_uid))
    push("owner", [text(owner.kind), text(owner.name)].filter(Boolean).join("/"))
    push("phase", text(b.phase))
    push("node", text(b.node))
  } else if (b.expected_replicas !== undefined) {
    kind = "replicas"
    push("deployment", `${text(b.deployment)}${ns ? ` -n ${ns}` : ""}`)
    push("must still have copies", String(b.expected_replicas))
  } else if (b.expected_template_hash !== undefined) {
    kind = "template"
    push("deployment", `${text(b.deployment)}${ns ? ` -n ${ns}` : ""}`)
    push("must still be on", `${shortHash(b.expected_template_hash)}${revision(b.expected_revision)}`)
    push("image now", images(b.expected_images))
    push("container", text(b.container))
    push("limits before", kv(b.prior_limits))
    push("settings before", kv(b.prior_env))
  } else {
    return null
  }
  push("checked at", fmtTime(text(b.observed_at)) || text(b.observed_at))
  return { state: "bound", kind, facts }
}

function resolveBinding(
  report: ActionReport,
  index: number,
  records: BindingRecord[],
): Binding {
  const params = report.parameters ?? {}
  for (const key of ["rollback_binding", "precondition"]) {
    const b = bindingFromParams(key, params[key])
    if (b) return b
  }
  // The plan's copy lost its parameters (an older run); the binding node's own
  // record still says whether the write was bound and why not.
  const record = records.find((r) => r.action_index === index)
  if (record?.bound === true) {
    return {
      state: "bound",
      kind: text(record.tool) || "write",
      facts: [["detail", "bound, but the act report's copy of the action carries no binding details"]],
    }
  }
  if (record?.bound === false) {
    return { state: "unbound", reason: text(record.reason) || "the binding step gave no reason" }
  }
  return { state: "none", note: NO_BINDING_NOTE }
}

function probabilityFor(action: ActionReport, report: ActReport): Field<Probability> {
  const p = action.calibrated_action_probability
  const t = action.minimum_autonomy_probability
  if (num(p) && num(t)) return { value: { probability: p, threshold: t, meets: p >= t } }
  if ((action.action_type ?? "").toLowerCase() === "escalate") {
    return { missing: "Not needed: an escalation only pages people and changes nothing in the cluster." }
  }
  const calibrated = action.confidence_calibrated ?? report.confidence_status === "calibrated"
  if (!calibrated) {
    const why = text(report.autonomy_blocked_reason) || "the model's confidence has never been tested against past results"
    const raw = num(report.raw_action_confidence)
      ? ` The model gave itself ${fmtNum(report.raw_action_confidence)}, but its own word is not enough to act without approval.`
      : ""
    return { missing: `Not known: ${why}.${raw}` }
  }
  if (num(p)) return { missing: `Probability ${fmtNum(p)} was recorded with no threshold to compare it against.` }
  return { missing: "Not recorded for this action." }
}

export function actionWhys(
  report: ActReport | null | undefined,
  metadata?: Record<string, unknown> | null,
): ActionWhy[] {
  const actions = report?.action_reports ?? []
  const records: BindingRecord[] = [
    ...((metadata?.write_preconditions as BindingRecord[] | undefined) ?? []),
    ...((metadata?.rollback_bindings as BindingRecord[] | undefined) ?? []),
  ].filter((r) => r && typeof r === "object")
  return actions.map((a, index) => {
    const decisionRaw = text(a.decision)
    const known = DECISION_LABEL[decisionRaw]
    const reversibilityRaw = text(a.reversibility)
    return {
      index,
      actionType: text(a.action_type) || "action",
      target: text(a.target),
      namespace: text(a.namespace),
      decision: decisionRaw
        ? { value: { raw: decisionRaw, label: known?.label ?? decisionRaw, tone: known?.tone ?? "sel" } }
        : { missing: "The gate recorded no decision for this action." },
      reason: text(a.reason) ? { value: sevName(text(a.reason)) } : { missing: "The gate recorded no reason." },
      probability: probabilityFor(a, report ?? {}),
      reversibility: reversibilityRaw
        ? { value: REVERSIBILITY_LABEL[reversibilityRaw] ?? reversibilityRaw }
        : { missing: "Not recorded." },
      binding: resolveBinding(a, index, records),
      command: text(a.command) || undefined,
    }
  })
}

/** The plan-level facts the per-action decisions rest on. */
export interface PlanWhy {
  aggregate: Field<string>
  severity: Field<string>
  rationale?: string
  unknownTelemetry: boolean
  noActions?: string
}

/** Every `SEV4` in a text as the rest of the dashboard writes it. */
function sevName(raw: string): string {
  return raw.replace(/\bSEV-?(\d)\b/g, "SEV-$1")
}

/** The severity Sentinel measured, when it is not the one on the alert. The
 * badge shows the alert's own label, so without this the page says SEV-3 and
 * the report below it says SEV4. */
export function measuredSeverity(alert: Severity, report: ActReport | null | undefined): string | undefined {
  const measured = sevName(text(report?.severity))
  return /^SEV-\d$/.test(measured) && measured !== sev(alert).label ? measured : undefined
}

export function planWhy(report: ActReport | null | undefined): PlanWhy {
  const r = report ?? {}
  const measured = sevName(text(r.severity))
  const policy = sevName(text(r.policy_severity))
  let severity: Field<string> = { missing: "Not recorded." }
  if (measured && policy && policy !== measured) {
    severity = { value: `${policy} (measured ${measured}, rounded up because the diagnosis was unsure)` }
  } else if (measured || policy) {
    severity = { value: policy || measured }
  }
  let noActions: string | undefined
  if ((r.action_reports ?? []).length === 0) {
    if (text(r.runbook_gap)) noActions = `No runbook prescribes a fix: ${text(r.runbook_gap)}`
    else if (text(r.planning_failed)) noActions = `The planner failed: ${text(r.planning_failed)}`
    else if (r.plan_present === false) noActions = "There was no remediation plan to gate."
    else noActions = "The act report lists no actions."
  }
  return {
    aggregate: text(r.aggregate_decision)
      ? { value: DECISION_LABEL[text(r.aggregate_decision)]?.label ?? text(r.aggregate_decision) }
      : { missing: "Not recorded." },
    severity,
    rationale: text(r.severity_rationale) || undefined,
    unknownTelemetry: r.unknown_telemetry === true,
    noActions,
  }
}

// ---------------------------------------------------------------------------
// Recovery probe
// ---------------------------------------------------------------------------

export interface ProbeWhy {
  status: string
  signal: string
  before: Field<string>
  after: Field<string>
  threshold: Field<string>
  improvement?: string
  detail?: string
  promql?: string
}

function reading(v: unknown, signal: string): string | null {
  if (!num(v)) return null
  if (signal === "alert_state") return `${fmtNum(v)} (${v >= 1 ? "firing" : "clear"})`
  return fmtNum(v)
}

/** The probe the live act node ran after a write, or why there is none.
 * `stage` is the report's, from `reportSource`: only the act step's own report
 * can say what ran, so a plan's missing probe claims nothing about writes. */
export function probeWhy(report: ActReport | null | undefined, stage: ReportStage = "act"): Field<ProbeWhy> {
  // Without an act report nothing is known about writes, so claim nothing.
  if (!report) return { missing: "No probe: there is no act report, so no record of a write to verify." }
  const r = report
  const v = r.verification
  if (!v || typeof v !== "object") {
    if (stage === "proposal") {
      return { missing: "No probe yet: this is the plan as proposed, and a probe runs only after a write." }
    }
    if (stage === "unconfirmed") {
      return {
        missing: "No probe recorded: this copy may be the plan as proposed, which never carries one, so it cannot show whether a write ran.",
      }
    }
    if (r.verification_error_type) {
      return { missing: `The probe itself failed (${r.verification_error_type}), so no reading was taken.` }
    }
    if (r.remediation_halted?.reason) {
      return { missing: `No probe: remediation was halted (${r.remediation_halted.reason}).` }
    }
    if (text(r.live_error)) return { missing: `No probe: the live remediation failed (${text(r.live_error)}).` }
    if (!Array.isArray(r.live_results)) {
      return { missing: "No probe: the act report records no live run of its actions, so there was nothing to verify." }
    }
    const executed = r.live_results.some((x) => (x.status ?? "").toUpperCase() === "EXECUTED")
    if (!executed) return { missing: "No probe: nothing was written to the cluster, so there was nothing to verify." }
    return {
      missing: "No probe recorded, though an action ran. Probes follow writes; notifications or reads get none.",
    }
  }
  const signal = text(v.signal)
  const before = reading(v.original_value, signal)
  const after = reading(v.current_value, signal)
  const threshold = num(v.threshold) ? fmtNum(v.threshold) : null
  return {
    value: {
      status: text(v.status) || "UNKNOWN",
      signal: signal === "alert_state" && text(v.alert_name) ? `alert ${text(v.alert_name)}` : signal || "unrecorded signal",
      before: beforeField(v, before),
      after: after !== null ? { value: after } : { missing: "No reading: the probe's query returned nothing." },
      threshold: threshold !== null ? { value: threshold } : { missing: "Not recorded." },
      improvement: num(v.improvement_pct) ? `${v.improvement_pct.toFixed(1)}%` : undefined,
      detail: text(v.detail) || undefined,
      promql: text(v.promql) || undefined,
    },
  }
}

function beforeField(v: Verification, before: string | null): Field<string> {
  const r = v.original_reading
  if (before !== null) {
    return { value: r?.taken_at ? `${before} (read ${fmtTime(r.taken_at)}, before the write)` : before }
  }
  if (text(r?.not_taken)) return { missing: `Not taken: ${text(r?.not_taken)}.` }
  if ("original_value" in v) return { missing: "Not taken: this signal is read only after the write." }
  return { missing: "Not recorded: reports written before the reading was kept hold only the probe's last reading." }
}

// ---------------------------------------------------------------------------
// Approval binding
// ---------------------------------------------------------------------------

/** One row of GET /incidents/{id}/approvals (mission_control.list_incident_approvals). */
export interface ApprovalRecord {
  id: string
  /** sha256 of the plan's canonical actions; the approve route and act_gate refuse any other. */
  action_hash: string
  /** As stored. A pending row is marked expired only when something next touches it. */
  status: string
  /** `status`, except a pending row past `expires_at` reads expired. */
  effective_status: string
  approver_user_id?: string | null
  approver?: { id: string; email: string; full_name?: string | null } | null
  /** `human` or `harness`: the benchmark harness signs in as an admin account,
   * so the approver alone cannot tell the two apart. Null: undecided, or
   * decided before it was recorded. */
  decided_by?: "human" | "harness" | null
  created_at: string
  expires_at: string
  decided_at?: string | null
}

/** The approval request the run itself names, and where it names it. */
export interface ApprovalLink {
  id: string
  hash: string | null
  /** `act_report`: act_gate recomputed the hash from the plan it ran and it
   * matched. `graph`: the latest plan in graph state opened this request.
   * `timeline`: the latest approval event names it. */
  via: "act_report" | "graph" | "timeline"
  /** Graph state records the gate accepting this approval. */
  approvedInGraph: boolean
}

function linkFrom(raw: unknown): { id: string; hash: string | null } | null {
  if (!raw || typeof raw !== "object") return null
  const r = raw as { approval_request_id?: unknown; action_hash?: unknown }
  const id = text(r.approval_request_id)
  return id ? { id, hash: text(r.action_hash) || null } : null
}

/**
 * Which approval request the shown report belongs to.
 *
 * 1. The act report's own `approval`, which act_gate copies in only when the
 *    hash matches the plan it is about to run.
 * 2. Graph state's `pending_approval`: approval_prepare sets it for each plan
 *    that needs a person and drops it for one that does not, so it is the
 *    latest plan's request. `metadata.approval` is never cleared and can be a
 *    previous run's, so it only confirms a match, never names a request.
 * 3. The latest `approval` timeline event, when graph state is gone.
 */
export function approvalLink(
  source: Field<ReportSource>,
  events: readonly TimelineEventLite[],
): ApprovalLink | null {
  if (!isMissing(source)) {
    const verified = linkFrom(source.value.report.approval)
    if (verified) return { ...verified, via: "act_report", approvedInGraph: true }
    const metadata = source.value.metadata ?? {}
    const pending = linkFrom(metadata.pending_approval)
    if (pending) {
      const approved = linkFrom(metadata.approval)
      const status = (metadata.approval as { status?: unknown } | undefined)?.status
      return {
        ...pending,
        via: "graph",
        approvedInGraph: approved?.id === pending.id && status === "approved",
      }
    }
  }
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i].event_type !== "approval") continue
    const named = linkFrom(events[i].payload)
    if (named) return { ...named, via: "timeline", approvedInGraph: false }
  }
  return null
}

/** `2026-12-21 12:00 UTC`, or the input if it is not a time. */
export function fmtTime(iso: string | null | undefined): string {
  const t = iso ? Date.parse(iso) : NaN
  if (Number.isNaN(t)) return text(iso)
  return `${new Date(t).toISOString().slice(0, 16).replace("T", " ")} UTC`
}

export const APPROVAL_STATUS: Record<string, { label: string; tone: string }> = {
  pending: { label: "awaiting approval", tone: "warn" },
  approved: { label: "approved", tone: "ok" },
  rejected: { label: "rejected", tone: "crit" },
  expired: { label: "expired", tone: "neutral" },
}

export interface ApprovalRow {
  id: string
  status: { label: string; tone: string }
  hash: string
  requested: string
  expires: string
  closed: Field<string>
  approver: Field<string>
  /** How this request relates to the plan above, when the run names it. */
  link?: { text: string; tone: "ok" | "warn" }
}

export interface ApprovalsWhy {
  rows: Field<ApprovalRow[]>
  /** The run names a request that has no record. */
  orphan?: string
}

function approverField(r: ApprovalRecord, effective: string): Field<string> {
  const a = r.approver
  const decider = r.decided_by
  if (a && text(a.email)) {
    const account = text(a.full_name) ? `${text(a.full_name)} (${text(a.email)})` : text(a.email)
    if (decider === "harness") return { value: `Benchmark harness, signed in as ${account}` }
    if (decider === "human") return { value: account }
    return { value: `${account}; whether a person or the benchmark harness was not recorded` }
  }
  if (decider === "harness") {
    return { value: "Benchmark harness; the account it signed in as is no longer in this organization" }
  }
  if (text(r.approver_user_id)) {
    return { missing: `User ${text(r.approver_user_id).slice(0, 8)}, no longer in this organization.` }
  }
  if (effective === "approved" || effective === "rejected") {
    return { missing: "Not named: the approver's account was deleted after the decision." }
  }
  if (effective === "pending") return { missing: "Nobody yet." }
  return { missing: "Nobody: the request lapsed, or was withdrawn when the incident resolved, before anyone decided." }
}

function closedField(r: ApprovalRecord, effective: string): Field<string> {
  if (r.status === "pending") {
    return effective === "expired"
      ? { missing: `Never marked: the window closed at ${fmtTime(r.expires_at)} and nothing has touched the request since.` }
      : { missing: "Still open." }
  }
  if (!text(r.decided_at)) return { missing: "Closed, but no time was recorded." }
  return { value: r.status === "expired" ? `marked expired ${fmtTime(r.decided_at)}` : fmtTime(r.decided_at) }
}

function linkNote(r: ApprovalRecord, link: ApprovalLink): ApprovalRow["link"] {
  if (link.hash && link.hash !== r.action_hash) {
    return {
      tone: "warn",
      text: `The run names this request with a different hash (${link.hash.slice(0, 12)}…). The approve route and the act step both refuse a mismatch.`,
    }
  }
  if (link.via === "act_report") {
    return { tone: "ok", text: "The plan above: the act step recomputed its hash before writing and found it equal to this one." }
  }
  if (link.via === "graph") {
    return {
      tone: "ok",
      text: link.approvedInGraph
        ? "The plan above opened this request and the gate accepted the approval; the act step checks the hash again before it writes."
        : "The plan above opened this request.",
    }
  }
  return { tone: "ok", text: "The plan above opened this request (from the timeline's approval event)." }
}

export function approvalsWhy(
  records: ApprovalRecord[] | null,
  error: string | null,
  link: ApprovalLink | null,
): ApprovalsWhy {
  if (error) return { rows: { missing: `Could not read the approval records: ${error}` } }
  if (!records) return { rows: { missing: "Loading the approval records." } }
  const orphan =
    link && !records.some((r) => r.id === link.id)
      ? `The run names approval request ${link.id.slice(0, 8)}, but this incident has no record of it.`
      : undefined
  if (records.length === 0) {
    return { rows: { missing: "No plan for this incident opened an approval request." }, orphan }
  }
  const rows = records.map((r) => {
    const effective = text(r.effective_status) || text(r.status)
    return {
      id: r.id,
      status: APPROVAL_STATUS[effective] ?? { label: effective || "unknown", tone: "neutral" },
      hash: r.action_hash,
      requested: fmtTime(r.created_at),
      expires: fmtTime(r.expires_at),
      closed: closedField(r, effective),
      approver: approverField(r, effective),
      link: link && link.id === r.id ? linkNote(r, link) : undefined,
    }
  })
  return { rows: { value: rows }, orphan }
}

// ---------------------------------------------------------------------------
// Run strip
// ---------------------------------------------------------------------------

export interface ModelRoute {
  model: string
  tasks: string[]
}

export interface ManifestWhy {
  jobId: string
  sha: string
  comparable: boolean
  nonComparableReasons: string[]
  runs: number
  codeSha?: string
  dirty?: boolean
  models: Field<ModelRoute[]>
}

/** The newest run manifest among this incident's jobs, or why there is none. */
export function manifestWhy(
  jobs: JobLite[] | null,
  jobsError: string | null,
  incidentId: string,
): Field<ManifestWhy> {
  if (jobsError) return { missing: `Could not read the job list: ${jobsError}` }
  if (jobs === null) return { missing: "Loading the job list." }
  const mine = jobs.filter((j) => j.incident_id === incidentId)
  if (mine.length === 0) return { missing: "No job in this cluster's job list ran this incident." }
  const withManifest = mine
    .filter((j) => j.run_manifest)
    .sort((a, b) => b.created_at.localeCompare(a.created_at))
  if (withManifest.length === 0) {
    return {
      missing: `${mine.length === 1 ? "This incident's job" : `None of this incident's ${mine.length} jobs`} left a run manifest, so the run cannot be compared or reproduced.`,
    }
  }
  const job = withManifest[0]
  const m = job.run_manifest as RunManifest
  const body = m.manifest ?? {}
  const provenance = (body.provenance ?? {}) as Record<string, unknown>
  const models = (body.models ?? {}) as Record<string, unknown>
  const routes = Array.isArray(models.routes) ? (models.routes as Record<string, unknown>[]) : []
  const byModel = new Map<string, string[]>()
  for (const r of routes) {
    const model = [text(r.provider), text(r.model_id)].filter(Boolean).join("/") || "unnamed model"
    const tasks = byModel.get(model) ?? []
    if (text(r.task_type)) tasks.push(text(r.task_type))
    byModel.set(model, tasks)
  }
  return {
    value: {
      jobId: job.id,
      sha: m.manifest_sha256,
      comparable: m.comparable,
      nonComparableReasons: m.non_comparable_reasons ?? [],
      runs: mine.length,
      codeSha: text(provenance.code_sha) || undefined,
      dirty: provenance.working_tree_dirty === true ? true : undefined,
      models: byModel.size > 0
        ? { value: [...byModel].map(([model, tasks]) => ({ model, tasks })) }
        : { missing: "The manifest names no model routes." },
    },
  }
}

export interface EvidenceWhy {
  source: Field<string>
  notes: { text: string; tone: "ok" | "warn" }[]
}

/** Where the run's cost and trace figures come from, in plain words. */
export function evidenceWhy(metrics: AgentMetrics | null, metricsError: string | null): EvidenceWhy {
  if (metricsError || !metrics) {
    return { source: { missing: metricsError ? `Could not read /agent-metrics: ${metricsError}` : "Loading /agent-metrics." }, notes: [] }
  }
  const ev = metrics.evidence_source
  const kind = text(ev?.kind)
  if (!ev || !kind) return { source: { missing: "/agent-metrics did not say where these figures come from." }, notes: [] }
  if (kind === "none") return { source: { missing: NOT_HERE }, notes: [] }
  if (kind === "live_recorder") {
    return {
      source: { value: "live: this API process's recorders" },
      notes: [{ text: "They hold the run from its first step until the API restarts.", tone: "ok" }],
    }
  }
  if (kind !== "job_record") return { source: { value: kind }, notes: [] }
  const id = text(ev.job_id).slice(0, 8) || "an unnamed job"
  const time = ev.completed_at ? `completed ${fmtTime(ev.completed_at)}` : ev.created_at ? `created ${fmtTime(ev.created_at)}` : ""
  const how = ev.column === "last_error" ? "when the run failed" : `(${text(ev.job_status) || "status not given"})`
  const notes: EvidenceWhy["notes"] = [
    {
      text:
        "This API process holds no live trace of the run: it has restarted since, or the run was on another " +
        "replica. These are the summaries the run saved on its job when it ended or paused for approval.",
      tone: "ok",
    },
  ]
  const newer = num(ev.newer_jobs_without_record) ? ev.newer_jobs_without_record : 0
  if (newer > 0) {
    notes.push({
      text: `${newer} newer job${newer === 1 ? "" : "s"} of this incident saved no summary: still running, or stopped before saving.`,
      tone: "warn",
    })
  }
  if (ev.accounting_scope === "split_at_approval") {
    notes.push({
      text: "A restart between the plan and its approval split the accounting in two; the figures below add both halves.",
      tone: "warn",
    })
  } else if (ev.resumed_after_approval) {
    notes.push({ text: "Includes the part of the run the approval resumed.", tone: "ok" })
  }
  return { source: { value: `saved on job ${id} ${how}${time ? `, ${time}` : ""}` }, notes }
}

export interface CostWhy {
  calls: Field<string>
  traceCost: Field<string>
  ledger: Field<string>
  tokens: Field<string>
  fallbacks: string[]
}

const NOT_HERE =
  "No run of this incident saved a summary, and this API process holds no live record of one. A run " +
  "still going on another replica, or one that stopped before saving, does not show here."

/** Why there is no figure when the accounting holds no model calls. */
function noCalls(metrics: AgentMetrics): string {
  const kind = metrics.evidence_source?.kind
  if (kind === "job_record") return "The summary the run saved holds no model calls."
  if (kind === "live_recorder") return "This API process has recorded no model calls for the run yet."
  return NOT_HERE
}

interface Half {
  calls: number
  cost: number | null
  bound?: string
  unfinished: number
  sources: string[]
  tokens: Tokens | null
  reasons: string
}

// Trace cost is published only on complete accounting; the root-scoped figure
// is in trace_completeness when the root trace exists, else in
// model_accounting (incident-scoped).
function half(ma: ModelAccounting, tc: TraceCompleteness): Half {
  return {
    calls: num(ma.calls) ? ma.calls : 0,
    cost: num(tc.cost_usd) ? tc.cost_usd : num(ma.cost_usd) ? ma.cost_usd : null,
    bound: tc.cost_bound ?? ma.cost_bound,
    unfinished: num(tc.unfinished_model_calls) ? tc.unfinished_model_calls : num(ma.unfinished_calls) ? ma.unfinished_calls : 0,
    sources: (tc.cost_sources?.length ? tc.cost_sources : ma.cost_sources) ?? [],
    tokens: tc.tokens ?? ma.tokens ?? null,
    reasons: (ma.completeness_reasons ?? []).join(", "),
  }
}

function tokenText(t: Tokens): string {
  const extra = [
    num(t.input) ? `${fmtInt(t.input)} in` : "",
    num(t.output) ? `${fmtInt(t.output)} out` : "",
    num(t.cache_read) && t.cache_read > 0 ? `${fmtInt(t.cache_read)} cache read` : "",
  ].filter(Boolean)
  return `${fmtInt(t.total ?? 0)}${extra.length ? ` (${extra.join(", ")})` : ""}`
}

export function costWhy(metrics: AgentMetrics | null, metricsError: string | null): CostWhy {
  if (metricsError || !metrics) {
    const why = metricsError ? `Could not read /agent-metrics: ${metricsError}` : "Loading /agent-metrics."
    return { calls: { missing: why }, traceCost: { missing: why }, ledger: { missing: why }, tokens: { missing: why }, fallbacks: [] }
  }
  const ma = metrics.model_accounting ?? {}
  const before = half(ma, metrics.trace_completeness ?? {})
  const split = metrics.after_approval
  const after = split ? half(split.model_accounting ?? {}, split.trace_completeness ?? {}) : null
  const calls = before.calls + (after?.calls ?? 0)
  const incompleteText = (h: Half) =>
    `model accounting is incomplete${h.reasons ? ` (${h.reasons})` : ""}`
  const incomplete = calls === 0 ? noCalls(metrics) : `Not known: ${incompleteText(before)}.`

  let traceCost: Field<string> = { missing: incomplete }
  if (after) {
    if (before.cost !== null && after.cost !== null) {
      const floor = before.bound === "lower_bound" || after.bound === "lower_bound"
      const cut = before.unfinished + after.unfinished
      traceCost = {
        value: [
          fmtUsd(before.cost + after.cost),
          floor ? `a floor: ${cut} call(s) were cut off in flight` : "exact",
          `split at approval: ${fmtUsd(before.cost)} before + ${fmtUsd(after.cost)} after`,
        ].join(", "),
      }
    } else {
      const side = (h: Half) => (h.cost !== null ? fmtUsd(h.cost) : `not known, ${incompleteText(h)}`)
      traceCost = {
        missing: `Not known in full: split at approval, before ${side(before)}; after ${side(after)}.`,
      }
    }
  } else if (before.cost !== null) {
    const parts = [fmtUsd(before.cost)]
    parts.push(before.bound === "lower_bound" ? `a floor: ${before.unfinished} call(s) were cut off in flight` : "exact")
    const priced = before.sources.map((s) => (s === "derived" ? "worked out from list prices" : `priced by ${s}`))
    parts.push(...priced)
    traceCost = { value: parts.join(", ") }
  }

  let tokens: Field<string> = { missing: incomplete }
  const bt = before.tokens
  if (after) {
    const at = after.tokens
    if (bt && num(bt.total) && at && num(at.total)) {
      tokens = {
        value: `${fmtInt(bt.total + at.total)} (split at approval: ${fmtInt(bt.total)} before + ${fmtInt(at.total)} after)`,
      }
    } else if (calls > 0) {
      tokens = { missing: "Not known in full: one half of the run split at approval has no complete token count." }
    }
  } else if (bt && num(bt.total)) {
    tokens = { value: tokenText(bt) }
  }

  const sl = metrics.spend_ledger
  let ledger: Field<string>
  if (!sl) ledger = { missing: "Not returned by /agent-metrics." }
  else if (sl.available === false) ledger = { missing: `The spend ledger could not be read (${sl.error ?? "no reason given"}).` }
  else if (!num(sl.incident_spent_usd)) ledger = { missing: "The ledger holds nothing for this incident." }
  else {
    const n = num(sl.incident_calls) ? ` over ${sl.incident_calls} call(s)` : ""
    ledger = { value: `${fmtUsd(sl.incident_spent_usd)}${n}` }
  }

  return {
    calls: calls > 0
      ? { value: after ? `${calls} (${before.calls} before approval + ${after.calls} after)` : String(calls) }
      : { missing: noCalls(metrics) },
    traceCost,
    ledger,
    tokens,
    fallbacks: [...(ma.fallbacks ?? []), ...(split?.model_accounting?.fallbacks ?? [])].map(
      (f) => `${f.from ?? "?"} → ${[f.to_provider, f.to_model].filter(Boolean).join("/") || "?"}`,
    ),
  }
}

export interface ReasonLine {
  code: string
  text: string
}

/** Plain words for a trace-completeness reason code; unknown codes pass through. */
export function describeReason(code: string): string {
  if (code === "root_trace_not_recorded") {
    return "No run of this incident saved a trace summary, and this API process holds no live trace of one. A run still going on another replica, or one that stopped before saving, does not show here."
  }
  if (code === "root_span_missing") return "The run's root span was never started."
  if (code === "root_span_not_finalized") return "The run is still going, or stopped without closing its trace."
  if (code === "root_span_failed") return "The run ended in an error."
  let m = /^missing_span:(.+)$/.exec(code)
  if (m) return `No ${m[1]} span was recorded.`
  m = /^missing_attribute:([^:]+):(.+)$/.exec(code)
  if (m) return `The ${m[1]} span is missing its ${m[2]} attribute.`
  if (code === "model_accounting:no_model_calls_recorded") return "No model calls were recorded."
  m = /^model_accounting:.+:trace_not_finalized$/.exec(code)
  if (m) return "A model call's trace was never finalized."
  m = /^model_accounting:(.+)$/.exec(code)
  if (m) return `Model accounting: ${m[1].replace(/_/g, " ")}.`
  return code.replace(/_/g, " ")
}

export interface CompletenessWhy {
  complete: Field<boolean>
  spans?: number
  errorSpans?: number
  rootTraceId?: string
  reasons: ReasonLine[]
}

export function completenessWhy(metrics: AgentMetrics | null, metricsError: string | null): CompletenessWhy {
  if (metricsError || !metrics) {
    return {
      complete: { missing: metricsError ? `Could not read /agent-metrics: ${metricsError}` : "Loading /agent-metrics." },
      reasons: [],
    }
  }
  const tc = metrics.trace_completeness
  if (!tc || typeof tc.complete !== "boolean") {
    return { complete: { missing: "/agent-metrics returned no trace completeness." }, reasons: [] }
  }
  const reasons = tc.complete
    ? []
    : (tc.completeness_reasons ?? []).map((code) => ({ code, text: describeReason(code) }))
  if (!tc.complete && reasons.length === 0) {
    reasons.push({ code: "unstated", text: "Marked incomplete with no reason given." })
  }
  return {
    complete: { value: tc.complete },
    spans: num(tc.spans) ? tc.spans : undefined,
    errorSpans: num(tc.error_spans) ? tc.error_spans : undefined,
    rootTraceId: text(tc.root_trace_id) || undefined,
    reasons,
  }
}

// ---------------------------------------------------------------------------
// What severity was measured from
// ---------------------------------------------------------------------------

function record(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null
}

function records(v: unknown): Record<string, unknown>[] {
  return Array.isArray(v) ? v.map(record).filter((r) => r !== null) : []
}

function strings(v: unknown): string[] {
  return Array.isArray(v) ? v.map(text).filter(Boolean) : []
}

const SEVERITY_FIELD: Record<string, string> = {
  error_rate: "error rate (0 to 1)",
  error_rate_slope: "error rate change per minute",
  slo_breached: "SLO breached",
  slo_burn_rate: "SLO burn rate",
}

export interface SeverityReading {
  field: string
  /** Missing when the input had no usable reading. */
  value: Field<string>
  source: string
  observed: string
}

/** The readings the severity rules used, one per input. An input with no
 * reading is listed as unknown: it is why a severity can be rounded up. */
export function severityEvidenceWhy(report: ActReport | null | undefined): Field<SeverityReading[]> {
  const raw = report?.severity_evidence
  if (!Array.isArray(raw)) return { missing: "Not recorded in this act report." }
  const rows = records(raw)
  if (rows.length === 0) return { missing: "The act report lists no readings for its severity." }
  return {
    value: rows.map((r) => {
      const name = text(r.field)
      const v = r.value
      let value: Field<string>
      if (r.unknown === true) value = { missing: "Unknown: no usable reading was taken." }
      else if (num(v)) value = { value: fmtNum(v) }
      else if (typeof v === "boolean") value = { value: v ? "yes" : "no" }
      else if (text(v)) value = { value: text(v) }
      else value = { missing: "No value recorded." }
      return {
        field: SEVERITY_FIELD[name] ?? (name.replace(/_/g, " ") || "unnamed reading"),
        value,
        source: text(r.source) || "source not recorded",
        observed: fmtTime(text(r.observed_at)) || "time not recorded",
      }
    }),
  }
}

// ---------------------------------------------------------------------------
// Hypotheses, in the order the model ranked them
// ---------------------------------------------------------------------------

export interface RankedHypothesis {
  rank: number
  hypothesis: string
  confidence: Field<string>
  service?: string
  faultMode?: string
  /** Why it was chosen (first) or ranked lower (the rest). */
  why: Field<string>
}

export interface Reflection {
  key: string
  /** `reflection 2 of 3`, over every run of this incident. */
  label: string
  at: string
  ranking: Field<RankedHypothesis[]>
  evidence: { claim: string; source: string; check?: { text: string; ok: boolean } }[]
  unknowns: { text: string; decisive: boolean }[]
  notes: { text: string; tone: "sub" | "warn" }[]
}

function confidenceField(v: unknown): Field<string> {
  return num(v) ? { value: fmtNum(v) } : { missing: "not given" }
}

/** Whether the cited source was found in what the agent ran. Says nothing about
 *  whether the claim reads it correctly. Older runs have no check. */
const CITATION_CHECKS: Record<string, { text: string; ok: boolean }> = {
  matched: { text: "Found in what the agent ran.", ok: true },
  runbook: { text: "From a runbook, not a live reading.", ok: true },
  alert: { text: "From the alert itself, not a live reading.", ok: true },
  unmatched: { text: "Not found in anything the agent ran.", ok: false },
}

function reflectionFrom(p: Record<string, unknown>): Pick<Reflection, "ranking" | "evidence" | "unknowns" | "notes"> {
  const none = { evidence: [], unknowns: [], notes: [] }
  if (p.status === "failed") {
    const why = text(p.error_type)
    return {
      ...none,
      ranking: { missing: `The reflection step failed${why ? ` (${why})` : ""}, so no hypothesis was formed.` },
    }
  }
  if (p.status === "no_findings") {
    return { ...none, ranking: { missing: "No specialist had reported a finding, so there was nothing to rank." } }
  }
  const rows = records(p.ranking).filter((r) => text(r.hypothesis))
  if (rows.length === 0) return { ...none, ranking: { missing: "This reflection's ranking could not be read." } }
  const decisive = new Set(strings(p.decisive_unknowns))
  const notes: Reflection["notes"] = []
  if (p.alternatives_reported === false) {
    notes.push({
      text: "The model returned no readable list of alternatives, so whether it weighed any is not known.",
      tone: "warn",
    })
  } else if (rows.length === 1) {
    notes.push({ text: "The model reported weighing no alternative.", tone: "sub" })
  }
  if (p.output_cut_off === true) {
    notes.push({ text: "The model's answer was cut off at its length limit, so parts may be missing.", tone: "warn" })
  }
  if (p.evidence_check === "unchecked") {
    notes.push({ text: "Its sources could not be checked against what it ran.", tone: "sub" })
  }
  const again = strings(p.reinvestigating)
  if (again.length > 0) {
    notes.push({ text: `Not settled: sent back for more evidence to ${again.join(", ")}.`, tone: "sub" })
  }
  return {
    ranking: {
      value: rows.map((r, i) => {
        const why = text(i === 0 ? r.reasoning : r.why_ranked_lower)
        return {
          rank: num(r.rank) ? r.rank : i + 1,
          hypothesis: text(r.hypothesis),
          confidence: confidenceField(r.confidence),
          service: text(r.affected_service) || undefined,
          faultMode: text(r.fault_mode) || undefined,
          why: why ? { value: why } : { missing: "The model gave no reason." },
        }
      }),
    },
    evidence: records(p.evidence).map((e) => ({
      claim: text(e.claim) || "claim not recorded",
      source: [text(e.source), text(e.reference)].filter(Boolean).join(": ") || "source not recorded",
      check: CITATION_CHECKS[text(e.check)],
    })),
    // The decisive ones are named separately and are not always repeated in `unknowns`.
    unknowns: [...new Set([...decisive, ...strings(p.unknowns)])].map((t) => ({ text: t, decisive: decisive.has(t) })),
    notes,
  }
}

/** The last reflection as graph state keeps it: the first hypothesis at the top
 *  level and the others beside it, not yet one ranked list. */
function reflectionFromState(status: GraphStatusLite | null): ReturnType<typeof reflectionFrom> | null {
  const a = record(status?.values?.reflector_analysis)
  if (!a || !text(a.hypothesis)) return null
  return reflectionFrom({
    ...a,
    ranking: [a, ...records(a.alternative_hypotheses)],
    alternatives_reported: Array.isArray(a.alternative_hypotheses),
  })
}

/**
 * Every reflection on this incident, oldest first. Runs from before each round
 * was put on the timeline still have the last one, in graph state. Failing
 * that, their summary event kept the final hypothesis alone; that is shown as
 * what it is, without inventing the ranking around it.
 */
export function hypothesesWhy(events: readonly TimelineEventLite[], status: GraphStatusLite | null = null): Field<Reflection[]> {
  const found = events.filter((e) => e.event_type === "hypotheses")
  if (found.length > 0) {
    return {
      value: found.map((e, i) => ({
        key: `reflection-${i}`,
        label: `reflection ${i + 1} of ${found.length}`,
        at: fmtTime(e.created_at) || "time not recorded",
        ...reflectionFrom(record(e.payload) ?? {}),
      })),
    }
  }
  const state = reflectionFromState(status)
  if (state) {
    const summary = [...events].reverse().find((e) => e.event_type === "summary")
    return {
      value: [{
        key: "state",
        label: "final ranking",
        at: fmtTime(summary?.created_at) || "time not recorded",
        ...state,
      }],
    }
  }
  for (let i = events.length - 1; i >= 0; i--) {
    const p = events[i].event_type === "summary" ? record(events[i].payload) : null
    if (!p || !text(p.hypothesis)) continue
    return {
      value: [
        {
          key: "summary",
          label: "final hypothesis only",
          at: fmtTime(events[i].created_at) || "time not recorded",
          ranking: {
            value: [
              {
                rank: 1,
                hypothesis: text(p.hypothesis),
                confidence: confidenceField(p.confidence),
                why: { missing: "Its reasoning was not recorded." },
              },
            ],
          },
          evidence: [],
          unknowns: [],
          notes: [
            { text: "This run stored no ranking, so any alternatives it weighed are not known.", tone: "warn" },
          ],
        },
      ],
    }
  }
  return { missing: "No reflection has been recorded for this incident." }
}

// ---------------------------------------------------------------------------
// Why the supervisor chose its plan

export interface PlanReasons {
  /** Its own words, with specialists named as they are on the page. */
  text: string
  /** Earlier incidents it cites by id, in the order it names them. */
  earlier: string[]
}

const INCIDENT_ID = /\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/gi

/** Null when the event holds no reasons, so the page shows nothing extra. */
export function planReasons(payload: unknown, incidentId: string): PlanReasons | null {
  const p = record(payload)
  let why = text(record(p?.plan)?.reasoning)
  if (!p || !why) return null
  // Some models escape their text twice, which leaves \" and \u2014 on the page.
  why = why.replace(/\\u([0-9a-f]{4})/gi, (_, hex: string) => String.fromCharCode(parseInt(hex, 16))).replace(/\\(["'])/g, "$1")
  const queue = Array.isArray(p.visible_queue) ? p.visible_queue : []
  const labels = Array.isArray(p.specialist_labels) ? p.specialist_labels : []
  queue.forEach((name, i) => {
    if (text(name) && text(labels[i])) why = why.replaceAll(text(name), text(labels[i]))
  })
  const ids = (why.match(INCIDENT_ID) ?? []).map((id) => id.toLowerCase())
  return {
    text: why.replace(INCIDENT_ID, (id) => id.slice(0, 8)),
    earlier: [...new Set(ids)].filter((id) => id !== incidentId.toLowerCase()),
  }
}

// ---------------------------------------------------------------------------
// What the run learned, or why it learned nothing
// ---------------------------------------------------------------------------

export const LEARNING_STATUS: Record<string, { label: string; tone: string }> = {
  stored: { label: "stored", tone: "ok" },
  stored_negative: { label: "stored as what not to repeat", tone: "warn" },
  not_stored: { label: "not stored", tone: "neutral" },
  failed: { label: "failed", tone: "crit" },
}

export interface LearningRow {
  name: string
  outcome: Field<{ label: string; tone: string; reason: string; reference?: string; href?: string }>
}

const LEARNED: [string, string][] = [
  ["skill", "Skill"],
  ["memory", "Incident memory"],
  ["runbook", "Runbook"],
]

/** Runs from before the three outcomes were written down still say what was
 *  stored, and whether the run counted as a success worth learning from. */
function olderLearning(report: ActReport): Field<LearningRow[]> {
  const r = report as Record<string, unknown>
  const gate = record(r.learning_eligibility)
  if (!gate && !("stored_incident_memory" in r)) {
    return { missing: "This act report does not record what was learned, or why nothing was." }
  }
  const reasons = strings(gate?.reasons).map((x) => x.replace(/^the /, "")).join("; ")
  const why = gate?.eligible_for_success === true
    ? "The fix worked, so this run could have been learned from, but nothing was saved. This release did not record why; newer runs do."
    : `Only a fix that ran and was confirmed is saved as something to repeat${reasons ? `. Here the ${reasons}` : ""}.`
  const row = (name: string, held: unknown, avoid = false): LearningRow => ({
    name,
    outcome: { value: held
      ? { ...LEARNING_STATUS[avoid ? "stored_negative" : "stored"], reason: avoid ? "Kept as something not to do again." : "Saved from this run.", reference: text(held) || undefined }
      : { ...LEARNING_STATUS.not_stored, reason: why } },
  })
  return {
    value: [
      row("Skill", r.recorded_skill || r.negative_exemplar, !r.recorded_skill && !!r.negative_exemplar),
      row("Incident memory", r.stored_incident_memory),
      row("Runbook", r.generated_runbook),
    ],
  }
}

export function learningWhy(source: Field<ReportSource>): Field<LearningRow[]> {
  if (isMissing(source)) return { missing: "Without an act report there is no record of what this run learned." }
  if (source.value.stage === "proposal") {
    return { missing: "The act step has not finished. A run learns only after its fix ran and was checked." }
  }
  const outcomes = record(source.value.report.learning_outcomes)
  if (!outcomes) return olderLearning(source.value.report)
  return {
    value: LEARNED.map(([key, name]) => {
      const o = record(outcomes[key])
      const outcome = text(o?.outcome)
      if (!o || !outcome) return { name, outcome: { missing: "Not recorded." } }
      const reference = text(o.reference) || undefined
      return {
        name,
        outcome: {
          value: {
            ...(LEARNING_STATUS[outcome] ?? { label: outcome, tone: "neutral" }),
            reason: text(o.reason) || "no reason recorded",
            reference,
            href: reference && /^https:\/\//.test(reference) ? reference : undefined,
          },
        },
      }
    }),
  }
}

// ---------------------------------------------------------------------------
// Specialist evidence: the stored transcripts behind each finding
// ---------------------------------------------------------------------------

/** One row of `/incidents/{id}/evidence`. */
export interface EvidenceArtifact {
  id: string
  kind: string
  source: string
  schema_version: number
  content_sha256: string
  byte_count: number
  stored_byte_count: number
  created_at: string
}

/** Text the server cut to a limit, with how much it left out. */
export interface BoundedText {
  text: string
  omitted_chars: number
}

/** `/incidents/{id}/evidence/{artifact_id}`: digest checked, credentials removed. */
export interface EvidenceDetail extends EvidenceArtifact {
  message_count: number
  omitted_messages: number
  messages: {
    type: string
    tool_name?: string | null
    tool_status?: string | null
    /** Absent from servers that predate it. */
    tool_call_id?: string | null
    content: BoundedText
    tool_calls: { id?: string | null; name: string; arguments: BoundedText }[]
  }[]
  raw_response: BoundedText
  tool_failures: Record<string, string>[]
}

export interface EvidenceRow {
  id: string
  agent: string
  /** The specialist's own short account, when it wrote one in prose. */
  finding: string
  sha: string
  size: string
  stored: string
  notes: string[]
}

export interface SpecialistEvidence {
  rows: Field<EvidenceRow[]>
  /** Findings on the timeline with no stored transcript behind them. */
  unbacked: string[]
}

/** The severity rule's own line, as points. A line of another shape is kept whole. */
export function severityPoints(line: string): string[] {
  const m = /^impact=([\d.]+)\((\w+)\)\s*×\s*urgency=([\d.]+)\((\w+)\)\s*→\s*SEV-?(\d)(?:;\s*(.*))?$/.exec(line.trim())
  if (!m) return [sevName(line)]
  const steps = m[6] ? m[6].split(/;\s*/) : []
  return [
    `Impact is ${m[2]} (${m[1]}) and urgency is ${m[4]} (${m[3]}), which makes it SEV-${m[5]}.`,
    ...steps.map((step) => {
      const raised = /^policy escalated to SEV-?(\d)\s*(?:\((.*)\))?$/.exec(step)
      if (raised) return `Raised to SEV-${raised[1]} by rule${raised[2] ? `: ${raised[2]}` : ""}.`
      if (step === "partial unknown fields present") return "Some of the readings were missing."
      return `${step[0].toUpperCase()}${sevName(step.slice(1)).replace(/\.?$/, ".")}`
    }),
  ]
}

export function agentLabel(agent: string): string {
  return agent.replace(/_agent$/, "").replace(/_/g, " ") || "unnamed specialist"
}

function fmtBytes(n: number): string {
  return n < 1024 ? `${n} B` : `${(n / 1024).toFixed(1)} KB`
}

function findingNotes(p: Record<string, unknown>): string[] {
  const notes: string[] = []
  // A refused call never reached its source, so it says nothing about whether
  // the source works. A failed one does.
  const failures = records(p.tool_failures)
  const refused = failures.filter((f) => f.kind === "call_not_run").length
  const failed = failures.length - refused
  if (refused > 0) notes.push(`${refused} question${refused === 1 ? "" : "s"} not allowed`)
  if (failed > 0) notes.push(`${failed} tool call${failed === 1 ? "" : "s"} failed`)
  const budget = record(p.specialist_turn_budget)
  if (budget && text(budget.cut_short)) notes.push(`stopped early: ${text(budget.cut_short)}`)
  else if (budget?.exhausted === true) notes.push(`used all ${num(budget.limit) ? budget.limit : "of its"} turns`)
  return notes
}

export function specialistEvidenceWhy(
  artifacts: EvidenceArtifact[] | null,
  error: string | null,
  events: readonly TimelineEventLite[],
  metadata: Record<string, unknown> | null,
): SpecialistEvidence {
  const byArtifact = new Map<string, string[]>()
  const findings = new Map<string, string>()
  const errors = record(metadata?.evidence_artifact_errors) ?? {}
  const unbacked: string[] = []
  for (const e of events) {
    if (e.event_type !== "finding") continue
    const p = record(e.payload)
    if (!p) continue
    const id = text(record(p.evidence_artifact_ref)?.artifact_id)
    if (id) {
      const seen = byArtifact.get(id) ?? []
      const said = text(e.content)
      // A cut-off copy of its Markdown report is not a short account.
      if (said && !/(^|\s)#{2,}\s/.test(said)) findings.set(id, said)
      byArtifact.set(id, [...new Set([...seen, ...findingNotes(p)])])
      continue
    }
    const agent = text(p.agent_name) || text(e.title)
    const failed = text(errors[text(p.agent_name)])
    unbacked.push(
      `${agentLabel(agent)}: its finding has no stored transcript` +
        (failed ? ` (saving it failed: ${failed}).` : "; why was not recorded."),
    )
  }
  let rows: Field<EvidenceRow[]>
  if (!artifacts) {
    rows = { missing: error ? `The stored evidence could not be read: ${error}` : "Loading the stored evidence." }
  } else if (artifacts.length === 0) {
    rows = { missing: "No specialist transcript is stored for this incident." }
  } else {
    rows = {
      value: artifacts.map((a) => ({
        id: a.id,
        agent: agentLabel(a.source),
        finding: findings.get(a.id) ?? "",
        sha: a.content_sha256,
        size: fmtBytes(a.byte_count),
        stored: fmtTime(a.created_at),
        notes: byArtifact.get(a.id) ?? [],
      })),
    }
    if (error) unbacked.push(`This list may be out of date; the last refresh failed: ${error}`)
  }
  return { rows, unbacked }
}
