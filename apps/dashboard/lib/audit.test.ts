import assert from "node:assert/strict"
import { test } from "node:test"

import { auditRecord, auditSentence, byDay, outcomeTone, readDetails } from "./audit.ts"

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
  assert.equal(readDetails("Lock set to True").line, "Turned on")
  assert.equal(readDetails("Lock set to False").line, "Turned off")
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

const lines = (d: Record<string, unknown>) => Object.fromEntries(auditRecord(d).facts.map((f) => [f.label, f.text]))

test("a scale reads as copies before and after, with its check and its undo", () => {
  const got = lines({
    action_type: "scale",
    parameters: { current_replicas: 1, replicas: 3, precondition: { expected_replicas: 1, observed_at: "2026-12-21T04:36:52.371493+00:00" } },
    execution_detail: JSON.stringify({ applied: true, status: "OK", replicas: 3, dry_run: false }),
    rollback_command: "kubectl scale --replicas=1",
  })
  assert.equal(got["What changed"], "1 copy became 3.")
  assert.equal(got["Safety check"], "The service was running 1 copy at 04:36:52 UTC. The change was allowed only if that was still true.")
  assert.equal(got["Result"], "The cluster accepted the change.")
  assert.equal(got["To undo it"], "kubectl scale --replicas=1")
  assert.equal(got["Why"], "No reason was stored with this action.")
})

test("a rollback names the version it really went to", () => {
  const got = lines({
    action_type: "rollback",
    parameters: { reason: "Bad release", target_revision: 23, rollback_binding: { expected_revision: 24, to_revision: 18 } },
    execution_detail: JSON.stringify({ applied: true, status: "OK" }),
  })
  assert.equal(got["Why"], "Bad release")
  assert.equal(got["What changed"], "Version 24 was replaced by version 18.")
  assert.equal("To undo it" in got, false)
})

test("a look at the settings changed nothing and shows what it read", () => {
  const rec = auditRecord({
    action_type: "inspect",
    parameters: { purpose: "Read the pool size" },
    execution_detail: JSON.stringify({
      mutated: false, status: "OK", replicas: 1,
      containers: [{ container: "app", image: "app:1", env: { MODE: null, RATE: "0.6", NOTE: "" }, indirected_env: ["MODE"], limits: { memory: "256Mi" }, requests: { memory: "128Mi" } }],
    }),
    rollback_command: null,
  })
  assert.deepEqual(rec.facts.map((f) => f.label), ["Why", "What changed"])
  assert.deepEqual(rec.readings[0].rows, [
    { name: "Copies running", value: "1" },
    { name: "Image", value: "app:1" },
    { name: "Memory", value: "128Mi reserved, 256Mi at most" },
    { name: "MODE", value: "Set in a ConfigMap or secret, so its value was not read" },
    { name: "RATE", value: "0.6" },
    { name: "NOTE", value: "Empty" },
  ])
})

test("an action that did not apply is never told as a change", () => {
  const failed = lines({ action_type: "restart", parameters: {}, execution_detail: "the cluster was unreachable", rollback_command: "undo" })
  assert.equal("What changed" in failed, false)
  assert.equal("To undo it" in failed, false)
  assert.equal(failed["Result"], "the cluster was unreachable")
  const trial = lines({ action_type: "scale", parameters: { replicas: 3 }, execution_detail: JSON.stringify({ dry_run: true, applied: false, status: "OK" }) })
  assert.equal(trial["What changed"], "Nothing. This was a trial run.")
})
