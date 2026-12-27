import { test } from "node:test"
import assert from "node:assert/strict"
import {
  budgetHistory,
  clusterSignal,
  fmtSpan,
  incidentName,
  incidentService,
  nestBranches,
  problemName,
  runSubject,
  runbookFacts,
  serviceBadge,
  serviceBudgetView,
  sourceTag,
  trendLines,
} from "./console.ts"
import type { Cluster } from "./console.ts"

test("an incident belongs to the service its title names, exactly", () => {
  assert.equal(incidentService("[cart] HighErrorRate"), "cart")
  assert.equal(incidentService("[Cart-Cache] checkout is slow"), "cart-cache")
  assert.equal(incidentService("Checkout is slow [cart]"), null)
})

test("a finding is tagged by the specialist it records, never by its words", () => {
  const finding = (agent_name?: string) => ({ event_type: "finding", payload: agent_name ? { agent_name } : null })
  assert.equal(sourceTag(finding("logs_agent"))?.label, "logs")
  assert.equal(sourceTag(finding("kubernetes_agent"))?.label, "k8s")
  assert.equal(sourceTag(finding("single_agent")), null)
  assert.equal(sourceTag(finding()), null)
  assert.equal(sourceTag({ event_type: "decision", payload: { agent_name: "logs_agent" } }), null)
})

test("a gap in the readings is a gap in the line, on a zero baseline", () => {
  const { lines, peak } = trendLines([0, 10, null, 5], 30, 12)
  assert.equal(peak, 10)
  assert.deepEqual(lines, ["0.0,11.0 10.0,1.0", "30.0,6.0 31.0,6.0"])
  assert.deepEqual(trendLines([null, null], 30, 12), { lines: [], peak: null })
  assert.deepEqual(trendLines([0, 0], 30, 12).lines, ["0.0,11.0 30.0,11.0"])
})

test("incident names read as words and typed titles are left alone", () => {
  assert.equal(incidentName("[checkout-service] CheckoutHighErrorRate"), "Checkout high error rate")
  assert.equal(incidentName("SLOBurnRate"), "SLO burn rate")
  assert.equal(incidentName("Payments are slow"), "Payments are slow")
})

test("lengths of time are in words", () => {
  assert.deepEqual([45_000, 671_000, 7_440_000, 90_000_000].map(fmtSpan), ["45s", "11m 11s", "2h 4m", "1d 1h"])
})

test("a run is named by its alert, or by its kind when the payload is unreadable", () => {
  const payload = JSON.stringify({ alert_name: "CheckoutHighErrorRate", alert_labels: { service: "checkout-service" } })
  assert.deepEqual(runSubject({ payload, job_type: "incident_response" }), { name: "Checkout high error rate", service: "checkout-service" })
  assert.deepEqual(runSubject({ payload: "{", job_type: "incident_response" }), { name: "Incident response", service: null })
  assert.deepEqual(runSubject({ payload: null, job_type: "scan" }), { name: "Scan", service: null })
})

test("the cluster's status says what was heard and when", () => {
  const at = new Date(Date.now() - 8000).toISOString()
  const say = (c: Partial<Cluster>) =>
    clusterSignal({ status: "online", last_heartbeat: at, prometheus_url: "http://p", ...c } as Cluster)
  assert.match(say({ heartbeat_source: "prometheus" }), /^Online, Prometheus answered [89]s ago$/)
  assert.match(say({ heartbeat_source: "prometheus", status: "offline" }), /^Offline, Prometheus last answered /)
  assert.match(say({ heartbeat_source: "alertmanager" }), /^Online, last alert /)
  assert.equal(say({ last_heartbeat: null }), "Offline, Prometheus has not answered")
  assert.equal(say({ last_heartbeat: null, prometheus_url: null }), "No signal yet. Add Prometheus in Settings.")
})

test("a service's budget is put in words, and no reading is never a full budget", () => {
  const row = { name: "checkout", failed_percent: 6.5, consumed_percent: 650, burn_rate_1h: 0, measured_hours: 720 }
  const spent = serviceBudgetView(row, 99, 30)
  assert.deepEqual([spent.remaining, spent.tone, spent.left], [0, "crit", "All spent"])
  assert.equal(spent.why, "6.5% of requests failed, 1% allowed. None failed in the last hour")
  assert.equal(serviceBudgetView({ ...row, failed_percent: 0.1, consumed_percent: 10 }, 99, 30).left, "90% left")
  assert.match(serviceBudgetView({ ...row, burn_rate_1h: 2 }, 99, 30).why, /2% failed in the last hour$/)
  const unread = serviceBudgetView({ ...row, failed_percent: null, consumed_percent: null }, 99, 30)
  assert.deepEqual([unread.remaining, unread.left], [null, "No reading"])
})

test("a budget says how many hours it rests on, and needs at least one", () => {
  const row = { name: "checkout", failed_percent: 0.2, consumed_percent: 20, burn_rate_1h: 0, measured_hours: 5 }
  const demo = serviceBudgetView(row, 99, 1)
  assert.deepEqual([demo.remaining, demo.left], [80, "80% left"])
  assert.equal(demo.why, "0.2% of requests failed in the 5 hours on record, 1% allowed. None failed in the last hour")
  const early = serviceBudgetView({ ...row, measured_hours: 0.5 }, 99, 1)
  assert.deepEqual([early.remaining, early.tone, early.left], [null, "unknown", "Too little history"])
  assert.match(early.why, /failed in the first hour on record, 1% allowed/)
  const note = (measured_hours: number) => budgetHistory({ target_percent: 99, window_days: 1, services: [{ ...row, measured_hours }] })
  assert.match(note(0.5) ?? "", /too early/)
  assert.equal(note(5), "Prometheus has 5 hours of readings for the last 24 hours, and the budgets cover only those.")
  assert.equal(note(24), null)
})

test("a runbook's properties read as words, and an empty one says so", () => {
  const rb = { id: "1", title: "OOM", service: "checkout-service", incident_type: "oom", severity: "high", path: "", alert_name: "—", owner_team: "Checkout" }
  assert.deepEqual(runbookFacts(rb).map((f) => `${f.label}: ${f.text}`), [
    "Alerts: Not filled in", "Service: checkout-service", "Problem it covers: Out of memory", "Severity: High", "Owned by: Checkout",
  ])
  assert.equal(problemName("high_error_rate"), "Requests failing")
  assert.equal(problemName("cpu_saturation"), "CPU near its limit")
  assert.equal(problemName("queue_backlog"), "Queue backlog")
  assert.equal(nestBranches("## Mitigation\n## Branch A\ntext ## Branch"), "## Mitigation\n### Branch A\ntext ## Branch")
})

test("a service with an open incident is never called healthy", () => {
  const checkout = { name: "checkout-service", status: "ok" as const }
  const incident = (over = {}) => ({ title: "[checkout-service] CheckoutMemoryLeak", status: "investigating" as const, severity: "critical" as const, ...over })
  const label = (s: Parameters<typeof serviceBadge>[0], list?: Parameters<typeof serviceBadge>[1]) => Object.values(serviceBadge(s, list)).join(" ")
  assert.equal(label(checkout, [incident()]), "crit Open incident")
  assert.equal(label(checkout, [{ ...incident(), severity: "medium" as const }]), "warn Open incident")
  for (const list of [undefined, null, [], [{ ...incident(), status: "resolved" as const }], [incident({ title: "[api-gateway] GatewayDown" })]]) {
    assert.equal(label(checkout, list), "ok Healthy")
  }
  assert.equal(serviceBadge({ ...checkout, status: "crit" }, [incident()]).cls, "crit")
  assert.notEqual(serviceBadge({ ...checkout, status: "crit" }, [incident()]).label, "Open incident")
})
