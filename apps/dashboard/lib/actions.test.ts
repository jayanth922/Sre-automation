import assert from "node:assert/strict"
import { test } from "node:test"

import { accountSentence } from "./account.ts"
import { ranActions } from "./actions.ts"
import type { ActReport } from "./why.ts"

const report = (plan: object, live?: object) =>
  ({ action_reports: [plan], ...(live ? { live_results: [live] } : {}) }) as unknown as ActReport
const only = (r: ActReport, by?: string) => ranActions(r, by).actions[0]

const rollback = {
  action_type: "rollback", target: "shop", decision: "requires_approval",
  parameters: { target_revision: 23, reason: "It broke. Go back.", rollback_binding: { expected_revision: 24, to_revision: 18 } },
}

test("a rollback says where it went, and that a rule overrode the plan", () => {
  const a = only(report(rollback, { action_type: "rollback", target: "shop", status: "EXECUTED", command: "x", detail: '{"status":"OK"}' }), "Approved by Ana.")
  assert.equal(a.title, "Rolled back shop")
  assert.deepEqual(a.state, { label: "Done", tone: "ok" })
  assert.equal(a.points[0], "Went back from revision 24 to revision 18")
  assert.match(a.points[1], /named revision 23.*chose 18/)
  assert.equal(a.permission, "Approved by Ana.")
  assert.equal(a.why.length, 2)
})

test("before anything runs, a plan is never worded as done", () => {
  const { ran, actions } = ranActions(report(rollback), "Approved by Ana.")
  assert.equal(ran, false)
  assert.equal(actions[0].title, "Roll back shop")
  assert.equal(actions[0].state.label, "Needs approval")
  assert.equal(actions[0].permission, undefined)
})

test("an approved plan whose incident closed first does not ask for approval again", () => {
  const { ran, actions } = ranActions(report(rollback), "Approved by Ana.", "unreported")
  assert.equal(ran, false)
  assert.equal(actions[0].state.label, "Approved, no result recorded")
  assert.equal(actions[0].permission, "Approved by Ana.")
})

test("a refusal gives its reason, without the code", () => {
  const a = only(report(rollback, { action_type: "rollback", target: "shop", status: "REFUSED", detail: "state_drift: deployment/shop moved on; nothing was written" }))
  assert.equal(a.title, "Roll back shop")
  assert.equal(a.state.label, "Refused")
  assert.deepEqual(a.points, ["Deployment/shop moved on; nothing was written"])
})

test("a write with an unknown outcome is not called failed or done", () => {
  const a = only(report(rollback, { action_type: "rollback", target: "shop", status: "ERROR", detail: "Live remediation outcome is unknown: timeout" }))
  assert.equal(a.state.label, "Not confirmed")
  assert.match(a.points[1], /may or may not/)
})

test("a write already in place claims no change, here or at the top", () => {
  const r = report(rollback, { action_type: "rollback", target: "shop", status: "EXECUTED", detail: "no write: already on the approved target; {}" })
  assert.equal(only(r).state.label, "Nothing to change")
  assert.doesNotMatch(accountSentence({ title: "[shop] X", status: "resolved", summary: null }, r, null), /rolled back/)
})

test("an inspection lists what it found", () => {
  const detail = JSON.stringify({ replicas: 1, containers: [{ container: "c", env: { RATE: "0", CRASH: null, DB_PASSWORD: "hunter2" }, indirected_env: ["CRASH"], limits: { memory: "256Mi" } }] })
  const a = only(report({ action_type: "inspect", target: "shop", decision: "autonomous" }, { action_type: "inspect", target: "shop", status: "EXECUTED", detail }))
  assert.deepEqual(a.points, ["RATE is 0", "CRASH comes from a ConfigMap or Secret, so its value is not shown", "DB_PASSWORD is set (value hidden)", "Limited to 256Mi memory", "Set to run 1 copy"])
  assert.match(a.permission ?? "", /Read only/)
  assert.doesNotMatch(a.raw ?? "", /hunter2/)
})

test("a setting change shows before and after, but never a secret", () => {
  const plan = { action_type: "config_change", target: "shop", parameters: { precondition: { prior_env: { RATE: "0.6" } } } }
  const a = only(report(plan, { action_type: "config_change", target: "shop", status: "EXECUTED", detail: '{"env":{"RATE":"0","API_KEY":"abc"}}' }))
  assert.deepEqual(a.points, ["RATE from 0.6 to 0", "API_KEY changed (value hidden)"])
})

test("an escalation lists what a person must do", () => {
  const plan = { action_type: "escalate", target: "pay", parameters: { what_a_human_must_do: "1) Call them. 2) Read it." } }
  const a = only(report(plan, { action_type: "escalate", target: "pay", status: "EXECUTED", detail: "Paged on-call." }))
  assert.deepEqual(a.asks, ["Call them.", "Read it."])
  assert.deepEqual(a.points, ["Paged on-call"])
})

test("a planned action with no result is shown as not run", () => {
  const r = { action_reports: [rollback, { action_type: "restart", target: "shop" }], live_results: [{ action_type: "rollback", target: "shop", status: "REFUSED" }] } as unknown as ActReport
  assert.equal(ranActions(r).actions[1].state.label, "Not run")
})

test("an approved plan reads as running, not as still needing approval", () => {
  const plan = { action_reports: [
    { action_type: "rollback", target: "checkout-service", decision: "requires_approval" },
    { action_type: "scale", target: "db", decision: "blocked" },
  ] } as unknown as ActReport
  assert.equal(ranActions(plan).actions[0].state.label, "Needs approval")
  const [fix, held] = ranActions(plan, "Approved by Ana.", "running").actions
  assert.equal(fix.state.label, "Approved, running")
  assert.equal(fix.permission, "Approved by Ana.")
  assert.equal(held.state.label, "Blocked")
})
