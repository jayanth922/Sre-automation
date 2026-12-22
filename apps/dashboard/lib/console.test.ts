import { test } from "node:test"
import assert from "node:assert/strict"
import {
  clusterSignal,
  fmtSpan,
  incidentName,
  incidentService,
  runSubject,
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
