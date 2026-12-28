import assert from "node:assert/strict"
import { test } from "node:test"

import { type Run, type RunOutcome, type RunState, causeLine, errorText, langfuseEffort, ownEffort, runBadge, runSentence, runSteps, runStory, settingChanges, unsettled } from "./runs.ts"

const run = (outcome: Partial<RunOutcome> | null, over: Partial<Run> = {}): Run => ({
  id: "r", job_type: "investigation", status: "completed", payload: null, result: null, logs: null, last_error: null,
  created_at: "2026-12-20T10:00:00Z", started_at: "2026-12-20T10:00:02Z", completed_at: "2026-12-20T10:03:02Z",
  outcome: outcome && ({ live_results: [], verification: null, ...outcome } as RunOutcome), ...over,
})
const rollback = (status = "EXECUTED") => [{ action_type: "rollback", target: "checkout-service", status }]

test("completed means an approved fix was acted on, cancelled that a person said no", () => {
  const group = (state: RunState) => runBadge(run({ state })).group
  assert.deepEqual((["fixed", "fix_failed", "fix_unconfirmed", "nothing_ran"] as const).map(group), Array(4).fill("completed"))
  assert.equal(group("declined"), "cancelled")
  assert.equal(group("waiting_approval"), "pending")
  for (const s of ["stopped", "handed_over", "no_fix", "approval_expired", "withdrawn", "error"] as const) assert.equal(group(s), "other")
})

test("a server that sends no outcome is never read as completed", () => {
  assert.equal(runBadge(run(null)).label, "Ended")
  assert.equal(runBadge(run(null, { status: "cancelled" })).label, "Stopped early")
  assert.match(runSentence(run(null)), /does not say/)
})

test("a run waiting for its answer can still change; an ended one cannot", () => {
  assert.equal(unsettled(run({ state: "waiting_approval" })), true)
  assert.equal(unsettled(run({ state: "declined" })), false)
})

test("each ending is one plain sentence", () => {
  assert.equal(runSentence(run({ state: "fixed", live_results: rollback() })), "The agent put back an earlier release of checkout, and it recovered.")
  assert.equal(runSentence(run({ state: "fix_failed", live_results: rollback("FAILED") })), "The fix was approved, but it could not be carried out.")
  assert.equal(runSentence(run({ state: "waiting_approval", approval: { status: "pending", expires_at: "2026-12-20T10:33:00Z" } })), "The agent has a fix ready. It runs only if someone replies “approve fix” in Slack by 10:33 UTC.")
  assert.equal(runSentence(run({ state: "approval_expired", approval: { status: "expired", expires_at: "2026-12-20T10:33:00Z" } })), "Nobody answered by 10:33 UTC, so the fix was not run.")
  assert.match(runSentence(run({ state: "stopped", stopped_by: "already_closed" })), /did not start/)
  assert.match(runSentence(run({ state: "stopped", stopped_by: "unknown" })), /was stopped before/)
})

test("a code fix is told by its pull request, not as a lost result", () => {
  const opened = run({ state: "pull_request", acted_at: "2026-12-20T10:20:00Z", approval: { status: "approved", decided_by: "human", decided_at: "2026-12-20T10:10:00Z" } })
  assert.match(runSentence(opened), /^The agent opened a pull request with a tested code fix\./)
  assert.equal(runBadge(opened).group, "completed")
  assert.match(runStory(opened)[1].text, /asked in Slack to test its code fix\.$/)
  assert.match(runStory(opened).at(-1)!.text, /^The agent opened a pull request/)
  assert.equal(unsettled(run({ state: "code_fix_running" })), true)
  assert.match(runSentence(run({ state: "code_fix_ended" })), /without a pull request/)
})

test("an error is explained from either place it is kept, without quoting it", () => {
  assert.match(errorText(run(null, { result: '{"error":"model spend is halted by an operator (x)"}' })), /Spending on the model had been paused/)
  assert.match(errorText(run(null, { last_error: "No model is set up for this cluster. Choose one" })), /could not start/)
  assert.match(errorText(run(null, { last_error: "KeyError: 'x'" })), /broke down/)
})

test("the story is in order and names who decided", () => {
  const story = runStory(run({
    state: "fixed", live_results: rollback(), verification: { status: "RESOLVED" }, acted_at: "2026-12-20T10:05:00Z",
    approval: { status: "approved", decided_by: "harness", decided_at: "2026-12-20T10:04:00Z" },
  }))
  assert.deepEqual(story.slice(1).map((s) => s.text), [
    "The agent finished investigating after 3m and asked in Slack to run its fix.",
    "The benchmark approved the fix.",
    "The agent put back an earlier release of checkout. A check afterwards found it had recovered.",
  ])
})

test("a step lasted from the line before it, past midnight too", () => {
  const logs = "[2026-12-20T23:59:00+00:00] Agent investigation started.\n[23:59:50] 🤖 AGENT_METRICS_AGENT: Step execution started.\n[00:00:10] 🤖 AGENT_LOGS_AGENT: Step finished.\n[00:00:11] 🤖 AGENT___INTERRUPT__: Step finished."
  assert.deepEqual(runSteps(run(null, { logs, started_at: "2026-12-20T23:59:00Z" })), [{ text: "Checked metrics", ms: 50000 }, { text: "Checked logs", ms: 20000 }])
})

test("figures not recorded stay unknown rather than zero", () => {
  assert.deepEqual(ownEffort(run(null)), { calls: null, tools: null, errors: null, tokens: null, cost: null, minimum: false })
  assert.equal(ownEffort(run(null, { result: '{"model_accounting":{"calls":3,"cost_usd":0,"tokens":{"total":9},"cost_bound":"lower_bound"}}' })).minimum, true)
  assert.equal(langfuseEffort({ state: "empty", traces: [] }), null)
  const t = { model_calls: 1, tool_calls: 2, errors: 0, tokens: 5, cost_usd: null }
  assert.deepEqual(langfuseEffort({ state: "ready", traces: [t, { ...t, cost_usd: 0.5 }] }), { calls: 2, tools: 4, errors: 0, tokens: 10, cost: 0.5, minimum: false })
})

test("the cause is the report's first sentence, unformatted", () => {
  assert.equal(causeLine(run(null, { result: '{"summary":"## TL;DR\\n**Checkout** ran out of memory. More text.\\n\\n## Root cause\\nA leak."}' })), "Checkout ran out of memory.")
  assert.equal(causeLine(run(null, { result: "not json" })), null)
})

test("settings are compared by name, and what always differs is left out", () => {
  const m = (names: string[]) => ({ tools: { schemas: names.map((name) => ({ name, description_sha256: "d", schema_sha256: "s" })) } })
  const rows = settingChanges([
    { path: "provenance.code_sha", left: "abcdef1234", right: "1234567890" },
    { path: "provenance.images.SENTINEL_API_IMAGE", left: "a", right: "b" },
    { path: "provenance.prompts.files.metrics_agent_prompt.sha256", left: "a", right: "b" },
    { path: "provenance.prompts.files.metrics_agent_prompt.bytes", left: 1, right: 2 },
    { path: "tools.io_reference.uri", left: "a", right: "b" },
    { path: "tools.schemas[0].name", left: "x", right: "a" },
    { path: "runtime.learned_memory_writes", left: "true", right: "false" },
  ], m(["b", "c"]), m(["a", "b", "c"]))
  assert.deepEqual(rows, [
    { what: "Sentinel version", left: "abcdef1", right: "1234567" },
    { what: "May save what it learned", left: "Yes", right: "No" },
    { what: "Instructions to the agents", left: "", right: "Changed for Metrics" },
    { what: "Tools only one run had", left: "None", right: "a" },
  ])
})
