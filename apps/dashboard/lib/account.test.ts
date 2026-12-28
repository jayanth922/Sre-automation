import assert from "node:assert/strict"
import { test } from "node:test"

import { accountSentence, accountSpans, actionText, codeFix, fixPhase, phaseBadge, totalText, unanswered } from "./account.ts"
import { ranActions } from "./actions.ts"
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
  assert.equal(accountSentence(inc(), ran("EXECUTED", "RESOLVED"), null), "Sentinel rolled back checkout-service and the recovery check passed.")
})

test("a fix nobody could verify is never called a recovery", () => {
  assert.match(accountSentence(inc(), ran("EXECUTED"), null), /but recovery was not confirmed\.$/)
  assert.match(accountSentence(inc(), ran("EXECUTED", "FAILED"), null), /did not clear\.$/)
})

test("an action that did not run is not claimed", () => {
  assert.equal(accountSentence(inc(), ran("REFUSED"), null), "Resolved, with no change made by Sentinel.")
  assert.equal(accountSentence(inc(), null, null), "Resolved. There is no record here of what fixed it.")
})

test("a plan waiting for approval names the action and who it waits on", () => {
  assert.equal(
    accountSentence(inc({ status: "awaiting_approval" }), ran("PENDING"), "waiting"),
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
  assert.equal(accountSentence(inc(), paged, null), "Sentinel changed nothing and asked a person to step in. The incident is now closed.")
})

test("a missing answer reads as not yet while the agent works, and as none afterwards", () => {
  assert.equal(unanswered("investigating").fix, "Nothing has been changed so far.")
  assert.equal(unanswered("resolved").fix, "No change was made.")
})

const request = (over: object) => ({ id: "a1", status: "pending", effective_status: "pending", created_at: at(4), expires_at: at(34), ...over }) as unknown as ApprovalRecord

test("an approved fix reads as running while the incident and the graph still say waiting", () => {
  const events = [ev("approval", 4)]
  const yes = request({ status: "approved", decided_at: at(6) })
  // The status row and the graph's pause both lag the approval.
  assert.equal(fixPhase("awaiting_approval", "WAITING_APPROVAL", events, [yes]), "running")
  assert.equal(fixPhase("remediation_in_progress", "RUNNING", events, [yes]), "running")
  assert.equal(phaseBadge(inc({ status: "awaiting_approval" }), "running").label, "Fix running")
  assert.equal(
    accountSentence(inc({ status: "awaiting_approval" }), ran("PENDING"), "running"),
    "Sentinel is applying the fix: roll back checkout-service.",
  )
  assert.doesNotMatch(unanswered("awaiting_approval", "running").worked, /Nothing/)
})

test("it stops reading as running once the result is in, or the run was cut off", () => {
  const yes = request({ status: "approved", decided_at: at(6) })
  assert.equal(fixPhase("awaiting_approval", "RUNNING", [ev("approval", 4), ev("act", 9)], [yes]), null)
  assert.equal(fixPhase("remediation_failed", "RUNNING", [ev("approval", 4)], [yes]), null)
  assert.equal(fixPhase("verification_unknown", null, [ev("approval", 4), ev("remediation_interrupted", 9)], [yes]), null)
  assert.equal(fixPhase("resolved", "WAITING_APPROVAL", [ev("approval", 4)], [request({})]), null)
})

test("an incident closed while its approved fix was finishing does not claim nothing changed", () => {
  // 2026-12-27, incident d23c6034: closed two minutes before the result came in.
  const yes = request({ status: "approved", decided_at: at(6) })
  const phase = fixPhase("resolved", null, [ev("approval", 4)], [yes])
  assert.equal(phase, "unreported")
  assert.equal(
    accountSentence(inc(), ran("PENDING"), phase),
    "Closed before Sentinel recorded the result of the approved fix: roll back checkout-service.",
  )
  assert.doesNotMatch(unanswered("resolved", phase).fix, /No change/)
  assert.equal(phaseBadge(inc(), phase).label, "Resolved")
  // The result settles it, and an approval nobody gave stays "no change".
  assert.equal(fixPhase("resolved", null, [ev("approval", 4), ev("act", 9)], [yes]), null)
  assert.equal(fixPhase("resolved", null, [ev("approval", 4)], [request({ status: "rejected", decided_at: at(6) })]), null)
  assert.equal(fixPhase("resolved", null, [ev("approval", 4)], null), null)
})

test("an unanswered or a newer request still waits, and a declined one does not", () => {
  const yes = request({ status: "approved", decided_at: at(6) })
  assert.equal(fixPhase("awaiting_approval", "WAITING_APPROVAL", [ev("approval", 4)], [request({})]), "waiting")
  assert.equal(fixPhase("awaiting_approval", null, [ev("approval", 4)], null), "waiting")
  const second = request({ id: "a2", created_at: at(12) })
  assert.equal(fixPhase("awaiting_approval", null, [ev("approval", 4), ev("act", 9), ev("approval", 12)], [second, yes]), "waiting")
  // The second request is on the timeline, but its record has not loaded.
  assert.equal(fixPhase("awaiting_approval", null, [ev("approval", 4), ev("act", 9), ev("approval", 12)], [yes]), "waiting")
  // A declined plan leaves the graph paused for good.
  assert.equal(fixPhase("investigated", "WAITING_APPROVAL", [ev("approval", 4)], [request({ status: "rejected", decided_at: at(6) })]), null)
})

test("a stopped investigation is not described as still going", () => {
  const phase = fixPhase("investigating", "RUNNING", [ev("finding", 2)], [], true)
  assert.equal(phase, "stopped")
  assert.equal(phaseBadge(inc({ status: "investigating" }), phase).label, "Stopped early")
  assert.match(accountSentence(inc({ status: "investigating" }), null, phase), /stopped before it finished .* changed nothing/)
  assert.match(unanswered("investigating", phase).cause, /was stopped/)
  // A run that is going, or an incident that has moved on, is left alone.
  assert.equal(fixPhase("investigating", "RUNNING", [], [], false), null)
  assert.equal(fixPhase("resolved", null, [], [], true), null)
  assert.equal(fixPhase("awaiting_approval", "WAITING_APPROVAL", [ev("approval", 4)], [], true), "waiting")
})

const step = (gate: string, status: string) =>
  ({ event_type: "act", created_at: at(5), payload: { source: "incident_remediation_workflow", gate, status } }) as unknown as TimelineEventLite

test("an incident whose code fix is under way is not called finished", () => {
  const parked = inc({ status: "investigated" })
  const said = (...events: TimelineEventLite[]) => [phaseBadge(parked, null, codeFix(events)).label, accountSentence(parked, null, null, codeFix(events))]
  const writing = step("generate_patch", "PENDING")
  assert.deepEqual(said(ev("act", 4), writing), ["Writing a fix", "Sentinel is writing a code fix. The live service has not been changed."])
  assert.match(said(writing, step("start_fix", "PENDING"))[1], /waiting for a person to approve testing it/)
  assert.equal(said(writing, step("start_fix", "APPROVED"))[0], "Testing the fix")
  assert.match(said(writing, step("raise_pr", "PENDING"))[1], /approve opening the pull request/)
  assert.match(said(writing, step("raise_pr", "PR_CREATED"), ev("alert_refired", 9))[1], /A person has to review and merge it/)
})

test("a code fix that ended without a pull request leaves the incident as investigated", () => {
  const parked = inc({ status: "investigated" })
  for (const events of [[], [step("start_fix", "DENIED")], [step("raise_pr", "EXPIRED")], [step("raise_pr", "PR_CREATION_FAILED")]]) {
    assert.equal(codeFix(events), null)
    assert.equal(accountSentence(parked, null, null, codeFix(events)), "Sentinel investigated and changed nothing.")
  }
})

test("a closed incident still says that a pull request was opened", () => {
  assert.match(accountSentence(inc(), null, null, codeFix([step("raise_pr", "PR_CREATED")])), /^Sentinel opened a pull request/)
  assert.equal(accountSentence(inc(), ran("REFUSED"), null, codeFix([step("raise_pr", "DENIED")])), "Resolved, with no change made by Sentinel.")
})

test("a request nobody answered in time no longer asks for an answer", () => {
  const plan = { action_reports: [{ action_type: "code_fix", target: "checkout-service", decision: "requires_approval" }] } as unknown as ActReport
  const late = request({ status: "pending", effective_status: "expired" })
  const marked = request({ status: "expired", effective_status: "expired", decided_at: at(35) })
  for (const status of ["awaiting_approval", "investigated"] as const) {
    for (const row of [late, marked]) {
      const phase = fixPhase(status, "WAITING_APPROVAL", [ev("approval", 4)], [row])
      assert.equal(phase, "expired")
      assert.equal(phaseBadge(inc({ status }), phase).label, "Approval expired")
      assert.equal(
        accountSentence(inc({ status }), plan, phase),
        "Sentinel wanted to write a code fix for checkout-service, but nobody approved it in time, so it changed nothing. The incident is still open.",
      )
    }
  }
  const closed = fixPhase("resolved", null, [ev("approval", 4)], [marked])
  assert.equal(phaseBadge(inc(), closed).label, "Resolved")
  assert.match(accountSentence(inc(), plan, closed), /The incident is now closed\.$/)
  assert.equal(ranActions(plan, undefined, "expired").actions[0].state.label, "Approval expired")
  assert.match(unanswered("investigated", "expired").fix, /nobody approved it in time/)
})

test("a newer request still waits after an older one expired, and a code fix's own gates are not this one", () => {
  const old = request({ status: "expired", effective_status: "expired", decided_at: at(35) })
  assert.equal(fixPhase("awaiting_approval", "WAITING_APPROVAL", [ev("approval", 4), ev("approval", 50)], [old]), "waiting")
  const gate = { ...ev("approval", 12), payload: { source: "incident_remediation_workflow", gate: "start_fix", status: "EXPIRED" } } as TimelineEventLite
  assert.equal(fixPhase("investigated", null, [ev("approval", 4), ev("act", 9), gate], [old]), null)
})

test("a code fix says whether it passed its test, and that the live service is unchanged", () => {
  const worked = (gate: string, status: string) => unanswered("investigated", null, codeFix([step(gate, status)])).worked
  assert.match(worked("start_fix", "PENDING"), /not been tested/)
  assert.match(worked("start_fix", "APPROVED"), /test is running/)
  assert.match(worked("retry_fix", "PENDING"), /failed/)
  for (const status of ["PENDING", "APPROVED", "PR_CREATED"]) assert.match(worked("raise_pr", status), /passed its test/)
  assert.match(worked("raise_pr", "PR_CREATED"), /only after a person merges/)
  assert.match(worked("raise_pr", "DENIED"), /Nothing ran/)
})
