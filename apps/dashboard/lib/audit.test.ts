import assert from "node:assert/strict"
import { test } from "node:test"

import { auditSentence, byDay, outcomeTone, readDetails } from "./audit.ts"

const row = (over = {}) => ({ action_type: "RESTART", actor_type: "agent", actor_id: "exec", resource_target: "payment-service", outcome: "EXECUTED", ...over })

test("only an executed action is told as done", () => {
  assert.equal(auditSentence(row()).did, "restarted payment-service")
  assert.equal(auditSentence(row({ outcome: "REFUSED" })).did, "was refused when it tried to restart payment-service")
  assert.equal(auditSentence(row({ outcome: "FAILED" })).did, "tried to restart payment-service")
  assert.equal(auditSentence(row({ outcome: null })).done, false)
})

test("people and the agent are told apart", () => {
  assert.equal(auditSentence(row()).who, "agent")
  const person = auditSentence(row({ action_type: "USER_PASSWORD_CHANGED", actor_type: "user", actor_id: "a@example.com", outcome: "SUCCESS" }))
  assert.deepEqual([person.who, person.actor, person.did], ["person", "a@example.com", "changed their password"])
})

test("details say what allowed the action, and only when the row does", () => {
  assert.equal(readDetails(JSON.stringify({ human_approved: true, gate_decision: "APPROVED", mode: "live" })).permission, "Approved before it ran")
  assert.equal(readDetails(JSON.stringify({ human_approved: false, mode: "dry_run" })).permission, "Ran without an approval, mode: dry run")
  assert.equal(readDetails(JSON.stringify({ command: "kubectl get pods" })).permission, null)
  assert.equal(readDetails("Invited a colleague").line, "Invited a colleague")
  assert.equal(readDetails(null).line, null)
})

test("an unknown outcome is neutral, never green", () => {
  assert.equal(outcomeTone("SOMETHING"), "neutral")
  assert.equal(outcomeTone(null), "neutral")
  assert.equal(outcomeTone("BLOCKED"), "crit")
})

test("rows group by UTC day and keep their order", () => {
  const days = byDay([{ timestamp: "2026-12-21T00:10:00Z" }, { timestamp: "2026-12-20T23:50:00Z" }, { timestamp: "bad" }])
  assert.equal(days.length, 3)
  assert.match(days[0].day, /21 December 2026/)
  assert.match(days[1].day, /20 December 2026/)
  assert.equal(days[2].day, "Date not recorded")
})
