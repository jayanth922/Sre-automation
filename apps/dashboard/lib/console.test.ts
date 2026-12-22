import { test } from "node:test"
import assert from "node:assert/strict"
import { incidentService, sourceTag, trendLines } from "./console.ts"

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
