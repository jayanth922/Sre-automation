// Shared types + helpers for the Sentinel console.
// Types mirror src/backend/schemas.py exactly so the UI renders real data.

export interface Cluster {
  id: string
  name: string
  status: "online" | "degraded" | "stale" | "offline" | "maintenance"
  last_heartbeat: string | null
  heartbeat_source?: string | null
  heartbeat_reason?: string | null
  created_at: string
  prometheus_url: string | null
  loki_url: string | null
  k8s_api_server: string | null
  k8s_ca_cert?: string | null
  github_repo: string | null
  notion_database_id: string | null
  metrics_config: string | null
  namespace: string | null
  llm_provider: string | null
  llm_key_saved?: boolean
  llm_model: string | null
  llm_base_url: string | null
  llm_router_enabled: boolean
  // Whether approved fixes are carried out, or only rehearsed.
  live_fixes_enabled?: boolean
  // null = not set: production, and 30 minutes.
  approval_ttl_minutes: number | null
  // null = not set: no code fix is written, because none could be tested.
  sandbox_runner_image?: string | null
}

export interface Org {
  id: string
  name: string
  created_at: string
  slack_team_id: string | null
  langfuse_public_key: string | null
  langfuse_host: string | null
  langfuse_project?: string | null
}

export type Severity = "critical" | "high" | "medium" | "low"
export type IncidentStatusT =
  | "open"
  | "investigating"
  | "investigated"
  | "awaiting_approval"
  | "remediation_in_progress"
  | "remediation_failed"
  | "verification_unknown"
  | "pending_acknowledgment"
  | "resolved"

export interface Incident {
  id: string
  cluster_id: string
  title: string
  description: string | null
  severity: Severity
  status: IncidentStatusT
  summary: string | null
  created_at: string
  resolved_at: string | null
  /** Lists only: what the act step recorded. Null when nothing was recorded. */
  outcome?: {
    live_results: { action_type?: string | null; target?: string | null; status?: string | null }[]
    verification: { status: string | null } | null
    pull_request?: boolean
  } | null
}

export interface TimelineEvent {
  id: string
  incident_id: string
  sequence: number
  event_type: string
  speaker_role: string
  title: string | null
  content: string
  payload: Record<string, unknown> | null
  pending_supervisor: boolean
  handled_at: string | null
  created_at: string
}

export interface Transcript {
  incident: Incident
  conversation_mode: "investigation" | "assistant"
  summary: string | null
  events: TimelineEvent[]
  /** The newest investigation was cancelled or gave up. Absent on an older server. */
  investigation_stopped?: boolean
}

export interface SLO {
  id: string
  cluster_id: string
  name: string
  sli_metric: string
  target: number
  window_days: number
  current_value: number | null
  error_budget_remaining: number | null
  last_calculated: string | null
}

// Every measured field is null when Prometheus could not answer for it.
export interface SLOStatus {
  slo: SLO
  current_value: number | null
  budget_consumed_percent: number | null
  window_coverage_percent: number | null
  burn_rate_1h: number | null
  burn_rate_6h: number | null
  is_breaching: boolean | null
}

export interface BudgetView {
  /** Budget left across the window, 0–100; null when it was not measured. */
  remaining: number | null
  tone: "ok" | "warn" | "crit" | "unknown"
  breaching: boolean
  current: number | null
  coverage: number | null
  burn1h: number | null
  burn6h: number | null
  /** Why `remaining` is null, in words for the page. */
  note: string | null
}

/** One SLO's status as the console draws it. `status` is null when the status
 *  request itself failed. Neither case may read as a full, healthy budget. */
export function budgetView(status: SLOStatus | null): BudgetView {
  if (!status) {
    return { remaining: null, tone: "unknown", breaching: false, current: null, coverage: null, burn1h: null, burn6h: null, note: "status unavailable" }
  }
  const base = {
    current: status.current_value,
    coverage: status.window_coverage_percent,
    burn1h: status.burn_rate_1h,
    burn6h: status.burn_rate_6h,
  }
  if (status.budget_consumed_percent === null) {
    return { ...base, remaining: null, tone: "unknown", breaching: false, note: "no data for this window" }
  }
  const remaining = Math.max(0, Math.round(100 - status.budget_consumed_percent))
  const tone = remaining < 15 ? "crit" : remaining < 40 ? "warn" : "ok"
  return { ...base, remaining, tone, breaching: status.is_breaching === true, note: null }
}

/** How fast the budget is going, against the pace the target allows, or null when neither window was measured. */
export function burnText(v: BudgetView): string | null {
  if (v.burn1h === null && v.burn6h === null) return null
  const x = (n: number | null) => (n === null ? "no reading" : n === 0 ? "none" : `${n < 10 ? n.toFixed(1) : Math.round(n)} times the allowed pace`)
  return `Spent in the last hour: ${x(v.burn1h)}. In the last 6 hours: ${x(v.burn6h)}`
}

/** Each service's budget against the cluster's availability target, the same
 *  target the agent uses for severity. `target_percent` is null when unset. */
export interface ServiceBudgets {
  target_percent: number | null
  window_days: number
  services: {
    name: string
    failed_percent: number | null
    consumed_percent: number | null
    burn_rate_1h: number | null
    measured_hours: number
  }[]
}

const spanOf = (hours: number) => {
  if (hours < 1) return "first hour"
  const n = Math.round(hours >= 48 ? hours / 24 : hours)
  return `${n} ${hours >= 48 ? "day" : "hour"}${n === 1 ? "" : "s"}`
}

/** The budget's window as it follows "over". */
export const windowText = (days: number) => (days === 1 ? "the last 24 hours" : `${days} days`)

/** One service's budget in words. No reading never reads as a full budget, and
 *  under an hour of readings is no verdict. A demo cluster is off between
 *  sessions, with no requests to miss, so gaps alone do not void a budget. */
export function serviceBudgetView(s: ServiceBudgets["services"][number], targetPercent: number, windowDays: number) {
  if (s.consumed_percent === null || s.failed_percent === null) {
    return { remaining: null, tone: "unknown" as const, left: "No reading", why: "No requests were measured" }
  }
  const remaining = Math.max(0, Math.round(100 - s.consumed_percent))
  const tone = remaining < 15 ? ("crit" as const) : remaining < 40 ? ("warn" as const) : ("ok" as const)
  const allowed = Number((100 - targetPercent).toFixed(3))
  const now =
    s.burn_rate_1h === null
      ? "No requests in the last hour"
      : s.burn_rate_1h === 0
        ? "None failed in the last hour"
        : `${Number((s.burn_rate_1h * allowed).toFixed(2))}% failed in the last hour`
  const held = s.measured_hours / (windowDays * 24)
  const over = held < 0.98 ? ` in the ${spanOf(s.measured_hours)} on record` : ""
  const why = `${Number(s.failed_percent.toFixed(2))}% of requests failed${over}, ${allowed}% allowed. ${now}`
  if (s.measured_hours < 1) return { remaining: null, tone: "unknown" as const, left: "Too little history", why }
  return {
    remaining,
    tone,
    left: s.consumed_percent >= 100 ? "All spent" : `${remaining}% left`,
    why,
  }
}

/** How much history the budgets rest on, or null when the whole window is held. */
export function budgetHistory(b: ServiceBudgets): string | null {
  const hours = Math.max(0, ...b.services.map((s) => s.measured_hours))
  if (hours >= b.window_days * 24 * 0.98) return null
  const span = b.window_days === 1 ? "the last 24 hours" : `the last ${b.window_days} days`
  return hours < 1
    ? `Prometheus has under an hour of readings for ${span}, so it is too early to say how much budget is left.`
    : `Prometheus has ${spanOf(hours)} of readings for ${span}, and the budgets cover only those.`
}

export interface MetricsSnapshot {
  latency: number | null
  errors: number | null
  /** Absent when the cluster saved no query for it. */
  cpu?: number | null
  mem?: number | null
}

export interface Analytics {
  weekly_incidents: { week: string; count: number }[]
  severity_distribution: { severity: string; count: number }[]
  stats: {
    total_incidents: number
    resolved: number
    resolution_rate_pct: number
    mttr_minutes: number
  }
  top_alerts: { title: string; count: number }[]
  cluster_name: string
}

export interface Recommendations {
  cluster_name: string
  recommendations: string | null
  /** Why a request for advice produced none, e.g. model spending is paused. */
  unavailable: string | null
  stats: { total: number; mttr_minutes: number; resolution_rate: number }
  generated_at: string | null
}

export interface NLQueryResult {
  question: string
  promql: string
  valid: boolean
  executed: boolean
  data: unknown
  /** The answer's unit ("%", "ms", "req/s", "errors"), null when the profile's own query sets it. */
  unit?: string | null
  /** The service the answer is scoped to; null means the whole cluster. */
  service?: string | null
  kind?: "error_rate" | "error_count" | "latency" | "request_count" | "traffic" | "cpu" | "memory" | null
  /** The period the number covers, such as "30m" or "24h"; null for a saved query. */
  window?: string | null
  quantile?: number | null
  by_service?: boolean
  note?: string | null
  history?: { start: number; step_seconds: number; hours: number; series: (number | null)[] } | null
  error: string | null
}

export interface RunbookDetail extends Runbook {
  content: string
}

export interface AuditEvent {
  id: string
  cluster_id: string
  action_type: string
  resource_target: string | null
  outcome: string | null
  actor_type: string | null
  actor_id: string | null
  details: string | null
  timestamp: string
}

export interface ServiceHealth {
  name: string
  workload: string
  status: "ok" | "warn" | "crit"
  rps: number | null
  error_pct: number | null
  p95_ms: number | null
  p99_ms: number | null
}

/** One service's recent history. A step with no reading is null. */
export interface ServiceTrends {
  start: number
  end: number
  step_seconds: number
  rps: (number | null)[]
  error_pct: (number | null)[]
  p95_ms: (number | null)[]
  /** Requests served and failed over the whole window; null when none were. */
  requests?: number | null
  failed?: number | null
}

/** The cluster-wide signals over time. */
export interface ClusterTrends {
  start: number
  step_seconds: number
  errors: (number | null)[]
  latency: (number | null)[]
  cpu?: (number | null)[]
}

/** Failure and p95 levels at which the API calls a service degraded or critical. */
export const LEVELS = { errors: { warn: 1, crit: 5 }, latency: { warn: 500, crit: 1000 } }

export interface Runbook {
  id: string
  title: string
  service: string
  incident_type: string
  severity: string
  /** Missing from an API older than these fields. */
  alert_name?: string
  owner_team?: string
  escalation_channel?: string
  path: string
}

const PROBLEMS: Record<string, string> = {
  oom: "Out of memory",
  imagepull: "Image cannot be pulled",
  crashloop: "Keeps restarting",
  latency: "Slow responses",
  dependency: "A service it depends on failing",
  saturation: "CPU near its limit",
  overview: "Shared rules",
  high_latency: "Slow responses",
  high_error_rate: "Requests failing",
  crash_loop: "Keeps restarting",
  image_pull: "Image cannot be pulled",
  cpu_saturation: "CPU near its limit",
  dependency_outage: "A service it depends on failing",
  service_down: "Service not running",
  memory: "Running out of memory",
  node_pressure: "Machine short on resources",
  stock: "Item out of stock",
  triage: "Choosing a runbook",
}

/** What a runbook covers, in words. A type with no entry is shown as written in Notion. */
export function problemName(type: string): string {
  return PROBLEMS[type.toLowerCase()] ?? cap(type.replace(/_/g, " "))
}

/** Branches are choices inside Mitigation, but Notion stores them at the same heading level. */
export function nestBranches(markdown: string): string {
  return markdown.replace(/^## (?=Branch )/gm, "### ")
}

/** A runbook's properties as labelled lines. Notion's empty ones say so. */
export function runbookFacts(rb: Runbook): { label: string; text: string }[] {
  const has = (v: string | undefined) => (v && v !== "—" ? v : null)
  const words = (v: string | undefined) => { const t = has(v); return t && cap(t.replace(/_/g, " ")) }
  const facts: [string, string | null, string | undefined][] = [
    ["Alerts", has(rb.alert_name), rb.alert_name],
    ["Service", has(rb.service), rb.service],
    ["Problem it covers", has(rb.incident_type) && problemName(rb.incident_type), rb.incident_type],
    ["Severity", words(rb.severity), rb.severity],
    ["Owned by", has(rb.owner_team), rb.owner_team],
    ["Get help in", has(rb.escalation_channel), rb.escalation_channel],
  ]
  return facts.filter(([, , raw]) => raw !== undefined).map(([label, text]) => ({ label, text: text ?? "Not filled in" }))
}

// ---------------------------------------------------------------------------

export const SEV = {
  critical: { label: "SEV-1", cls: "s1", tone: "crit" },
  high: { label: "SEV-2", cls: "s2", tone: "warn" },
  medium: { label: "SEV-3", cls: "s3", tone: "warn" },
  low: { label: "SEV-4", cls: "s4", tone: "sel" },
} as const

export function sev(s: Severity) {
  return SEV[s] ?? SEV.medium
}

const INCIDENT_STATUS_BADGE: Record<IncidentStatusT, { label: string; cls: string }> = {
  "open": { label: "Open", cls: "crit" },
  "investigating": { label: "Investigating", cls: "sel" },
  "investigated": { label: "Investigated, nothing changed", cls: "warn" },
  "awaiting_approval": { label: "Awaiting approval", cls: "warn" },
  "remediation_in_progress": { label: "Fix running", cls: "sel" },
  "remediation_failed": { label: "Fix failed", cls: "crit" },
  "verification_unknown": { label: "Fix not confirmed", cls: "warn" },
  "pending_acknowledgment": { label: "Fix verified, needs acknowledgment", cls: "warn" },
  "resolved": { label: "Resolved", cls: "ok" },
}

export function statusBadge(s: IncidentStatusT, summary?: string | null): { label: string; cls: string } {
  if (s === "open" && summary?.startsWith("Investigation Attempt Failed")) {
    return { label: "Investigation failed", cls: "warn" }
  }
  // The spend rails refused a model call (a cap, the halt switch or missing
  // metering) and ended the run; the summary names which.
  if (s === "open" && summary?.startsWith("Investigation stopped by the spend rails")) {
    return { label: "Stopped by the spend cap", cls: "warn" }
  }
  return INCIDENT_STATUS_BADGE[s]
}

export function clusterStatusTone(s: Cluster["status"]): string {
  if (s === "online") return "var(--ok)"
  // Not red: it means Sentinel cannot hear the cluster, not that it is down.
  return "var(--warn)"
}

/** What the cluster's status square means, in words. The API asks the cluster's
 *  Prometheus every 15 seconds; an alert arriving counts as a signal too. */
export function clusterSignal(c: Cluster): string {
  if (c.status === "maintenance") return "In maintenance, break glass is on"
  if (!c.last_heartbeat) {
    return c.prometheus_url ? "Offline, Prometheus has not answered" : "No signal yet. Add Prometheus in Settings."
  }
  const ago = timeAgo(c.last_heartbeat)
  const what =
    c.heartbeat_source === "prometheus"
      ? `Prometheus ${c.status === "online" ? "answered" : "last answered"} ${ago}`
      : c.heartbeat_source === "alertmanager"
        ? `last alert ${ago}`
        : `last signal ${ago}`
  return `${cap(c.status)}, ${what}`
}

export function cap(s: string): string {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s
}

/** "6m ago", "2h 14m ago", "3d ago" */
export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "—"
  const then = new Date(iso).getTime()
  if (Number.isNaN(then)) return "—"
  const s = Math.max(0, Math.floor((Date.now() - then) / 1000))
  if (s < 60) return `${s}s ago`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m ago`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h}h ${m % 60}m ago`
  const d = Math.floor(h / 24)
  return `${d}d ${h % 24}h ago`
}

/** Elapsed clock "MM:SS" or "HH:MM" between start and (end|now). */
export function elapsed(startIso: string, endIso?: string | null): string {
  const start = new Date(startIso).getTime()
  const end = endIso ? new Date(endIso).getTime() : Date.now()
  let s = Math.max(0, Math.floor((end - start) / 1000))
  const h = Math.floor(s / 3600)
  s -= h * 3600
  const m = Math.floor(s / 60)
  s -= m * 60
  const p = (n: number) => String(n).padStart(2, "0")
  return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`
}

export function fmtTimeUTC(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return "—"
  return d.toISOString().slice(11, 19)
}

/** "2026-12-20 14:03:09" in UTC, for records that span days. */
export function fmtDateTimeUTC(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return "—"
  return `${d.toISOString().slice(0, 10)} ${d.toISOString().slice(11, 19)}`
}

/** The API's own reason for a failed request (FastAPI's string `detail`),
 *  else `fallback`. A 503 that names the missing setting is more use than a
 *  generic "unreachable". */
export function apiErrorDetail(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === "string" && detail.trim() ? detail : fallback
}

export function round(n: number | null | undefined, dp = 2): string {
  if (n === null || n === undefined || Number.isNaN(n)) return "—"
  return n.toFixed(dp)
}

/**
 * The service an alert-opened incident is about: `[service] AlertName` is how
 * the webhook titles it. Null for a title that names none, such as an incident
 * opened by hand.
 */
export function incidentService(title: string): string | null {
  return /^\[([^\]]+)\]/.exec(title)?.[1].trim().toLowerCase() ?? null
}

const HEALTH = { ok: "Healthy", warn: "Degraded", crit: "Critical" } as const

/**
 * The badge a service wears. Its readings cover failures and response time
 * only, so a leak or a crash loop leaves them clean: a service with an open
 * incident is never called healthy.
 */
export function serviceBadge(s: Pick<ServiceHealth, "name" | "status">, incidents?: Pick<Incident, "title" | "status" | "severity">[] | null): { cls: string; label: string } {
  if (s.status !== "ok") return { cls: s.status, label: HEALTH[s.status] }
  const tones = (incidents ?? [])
    .filter((i) => i.status !== "resolved" && incidentService(i.title) === s.name.toLowerCase())
    .map((i) => sev(i.severity).tone)
  if (tones.length === 0) return { cls: "ok", label: HEALTH.ok }
  return { cls: tones.includes("crit") ? "crit" : "warn", label: "Open incident" }
}

/**
 * An incident's title for reading: the alert name in words, with the service
 * apart from it. "[orders-api] OrdersHighErrorRate" becomes "Orders
 * high error rate". A title someone typed is left exactly as it is.
 */
export function incidentName(title: string): string {
  const bare = title.replace(/^\[[^\]]+\]\s*/, "").trim()
  if (!/^[A-Z][A-Za-z0-9]+$/.test(bare)) return bare || title
  const words = bare.replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2").split(" ")
  return words.map((w, i) => (i === 0 || /^[A-Z0-9]{2,}$/.test(w) ? w : w.toLowerCase())).join(" ")
}

/** A length of time in words: "11m 11s", "2h 4m", "45s". */
export function fmtSpan(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return s % 60 ? `${m}m ${s % 60}s` : `${m}m`
  const h = Math.floor(m / 60)
  if (h < 24) return m % 60 ? `${h}h ${m % 60}m` : `${h}h`
  return `${Math.floor(h / 24)}d ${h % 24}h`
}

const SPECIALIST_TAGS: Record<string, { cls: string; label: string }> = {
  metrics_agent: { cls: "metric", label: "metric" },
  logs_agent: { cls: "logs", label: "logs" },
  kubernetes_agent: { cls: "k8s", label: "k8s" },
  github_agent: { cls: "deploy", label: "github" },
  runbooks_agent: { cls: "book", label: "runbook" },
}

/**
 * Where a finding's evidence came from: the specialist the event records. Other
 * events record no single source, so they get no tag rather than a guess from
 * the words in them.
 */
export function sourceTag(ev: Pick<TimelineEvent, "event_type" | "payload">): { cls: string; label: string } | null {
  if (ev.event_type !== "finding") return null
  return SPECIALIST_TAGS[String(ev.payload?.agent_name ?? "")] ?? null
}

/** Golden-signal error-rate → status tone. */
export function errTone(pct: number | null): "ok" | "warn" | "crit" {
  if (pct === null) return "ok"
  if (pct >= 5) return "crit"
  if (pct >= 1) return "warn"
  return "ok"
}

/** Error-rate → table cell colour class (matches .sx-tbl td.bad / td.warnc). */
export function errCls(pct: number | null): string {
  const t = errTone(pct)
  return t === "crit" ? "bad" : t === "warn" ? "warnc" : ""
}

/**
 * A trend as polylines from a zero baseline: one per unbroken run of readings,
 * so a gap in the data is a gap in the line. A lone reading becomes a dash.
 * `top` is the value at full height; left out, the peak fills the plot.
 */
export function trendLines(series: (number | null)[], w: number, h: number, top?: number): { lines: string[]; peak: number | null } {
  const readings = series.filter((v): v is number => v !== null)
  if (readings.length === 0) return { lines: [], peak: null }
  const peak = Math.max(...readings)
  const full = top ?? peak
  const step = w / Math.max(1, series.length - 1)
  const y = (v: number) => (h - 1 - (full > 0 ? v / full : 0) * (h - 2)).toFixed(1)
  const lines: string[] = []
  let run: string[] = []
  const flush = () => {
    if (run.length === 1) run.push(`${(Number(run[0].split(",")[0]) + 1).toFixed(1)},${run[0].split(",")[1]}`)
    if (run.length) lines.push(run.join(" "))
    run = []
  }
  series.forEach((v, i) => {
    if (v === null) flush()
    else run.push(`${(i * step).toFixed(1)},${y(v)}`)
  })
  flush()
  return { lines, peak }
}

/** What an agent run was for, read from the alert that started it. */
export function runSubject(job: { payload?: string | null; job_type: string }): { name: string; service: string | null } {
  try {
    const p = JSON.parse(job.payload ?? "") as { alert_name?: unknown; alert_labels?: { service?: unknown } }
    if (typeof p.alert_name === "string" && p.alert_name) {
      const service = p.alert_labels?.service
      return { name: incidentName(p.alert_name), service: typeof service === "string" ? service : null }
    }
  } catch {
    // No readable payload: the kind of job is all that is known.
  }
  return { name: cap(job.job_type.replace(/_/g, " ")), service: null }
}
