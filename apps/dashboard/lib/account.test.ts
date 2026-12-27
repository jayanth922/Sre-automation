import assert from "node:assert/strict"
import { test } from "node:test"

import { accountSentence, accountSpans, actionText, totalText, unanswered } from "./account.ts"
import type { ActReport, ApprovalRecord, TimelineEventLite } from "./why.ts"

const T0 = Date.UTC(2026, 11, 20, 10, 0, 0)
const at = (min: number) => new Date(T0 + min * 60_000).toISOString()
const inc = (over = {}) => ({ title: "[checkout-service] CheckoutHighErrorRate", status: "resolved" as const, summary: null, ...over })
const ran = (status: string, verdict?: string) =>
  ({
    action_reports: [{ action_type: "rollback", target: "checkout-service" }],
    live_results: [{ action_type: "rollback", target: "checkout-service", status }],
    ...(verdict ? { verification: { status: verdict } } : {}),
  }) as unknown as ActReport
const ev = (event_type: string, min: number) => ({ event_type, created_at: at(min) }) as unknown as TimelineEventLite
const decided = (by: string, min: number) => ({ decided_by: by, decided_at: at(min) }) as unknown as ApprovalRecord

test("a verified fix says what was done and that it was checked", () => {
  assert.equal(accountSentence(inc(), ran("EXECUTED", "RESOLVED"), false), "Sentinel rolled back checkout-service and the recovery check passed.")
})

test("a fix nobody could verify is never called a recovery", () => {
  assert.match(accountSentence(inc(), ran("EXECUTED"), false), /but recovery was not confirmed\.$/)
  assert.match(accountSentence(inc(), ran("EXECUTED", "FAILED"), false), /did not clear\.$/)
})

test("an action that did not run is not claimed", () => {
  assert.equal(accountSentence(inc(), ran("REFUSED"), false), "Resolved, with no change made by Sentinel.")
  assert.equal(accountSentence(inc(), null, false), "Resolved. There is no record here of what fixed it.")
})

test("a plan waiting for approval names the action and who it waits on", () => {
  assert.equal(
    accountSentence(inc({ status: "awaiting_approval" }), ran("PENDING"), true),
    "Sentinel wants to roll back checkout-service and is waiting for a person to approve it.",
  )
})

test("an unknown action type still reads as a sentence", () => {
  assert.equal(actionText({ action_type: "drain_node", target: "node-1" }, "todo"), "run drain node on node-1")
})

test("time is split where the record says each part ended", () => {
  const spans = accountSpans({ created_at: at(0), resolved_at: at(11) }, [ev("approval", 4), ev("act", 11)], [decided("human", 6)], T0)
  assert.deepEqual(spans.map((s) => [s.who, s.ms / 60_000]), [["agent", 4], ["person", 2], ["check", 5]])
})

test("the harness approving is not counted as a person", () => {
  const spans = accountSpans({ created_at: at(0), resolved_at: at(11) }, [ev("approval", 4), ev("act", 11)], [decided("harness", 6)], T0)
  assert.equal(spans[1].who, "wait")
})

test("an unrecorded decision time is named, not guessed", () => {
  const spans = accountSpans({ created_at: at(0), resolved_at: at(11) }, [ev("approval", 4), ev("act", 11)], null, T0)
  assert.match(spans[1].label, /not recorded/)
})

test("an open incident runs to now", () => {
  const spans = accountSpans({ created_at: at(0), resolved_at: null }, [ev("approval", 4)], [], T0 + 9 * 60_000)
  assert.deepEqual(spans.map((s) => [s.label, s.ms / 60_000]), [["Investigating", 4], ["Waiting for a person", 5]])
  assert.equal(totalText({ created_at: at(0), resolved_at: null }, T0 + 9 * 60_000), "Open for 9m")
})

test("calling a person is not reported as a fix", () => {
  const paged = { live_results: [{ action_type: "escalate", target: "payment-service", status: "EXECUTED" }] } as unknown as ActReport
  assert.equal(accountSentence(inc(), paged, false), "Sentinel changed nothing and asked a person to step in. The incident is now closed.")
})

test("a missing answer reads as not yet while the agent works, and as none afterwards", () => {
  assert.equal(unanswered("investigating").fix, "Nothing has been changed so far.")
  assert.equal(unanswered("resolved").fix, "No change was made.")
})
