// Run: `npm test` (node --test; Node 24 strips the types itself).
import { test } from "node:test"
import assert from "node:assert/strict"
import type { ActReport, AgentMetrics, ApprovalRecord, EvidenceArtifact, Field, JobLite, ReportSource, TimelineReports } from "./why.ts"
import {
  actionWhys,
  approvalLink,
  approvalsWhy,
  completenessWhy,
  costWhy,
  describeReason,
  evidenceWhy,
  fmtTime,
  hypothesesWhy,
  learningWhy,
  manifestWhy,
  planWhy,
  probeWhy,
  reportSource,
  severityEvidenceWhy,
  specialistEvidenceWhy,
  timelineReports,
  measuredSeverity,
  planReasons,
  severityPoints,
} from "./why.ts"

function value<T>(f: Field<T>): T {
  if ("missing" in f) assert.fail(`expected a value, got missing: ${f.missing}`)
  return f.value
}

function missing<T>(f: Field<T>): string {
  if (!("missing" in f)) assert.fail(`expected missing, got ${JSON.stringify(f.value)}`)
  assert.ok(f.missing.trim().length > 0, "a missing field must say why")
  return f.missing
}

const HASH_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
const HASH_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

// ---------------------------------------------------------------- source

const NO_TIMELINE: TimelineReports = { act: null, approval: null }

test("the timeline gives the latest act and approval reports, by event type only", () => {
  const plan: ActReport = { summary: "plan" }
  const ran: ActReport = { summary: "ran" }
  const got = timelineReports([
    { event_type: "approval", payload: { act_report: { summary: "older plan" } } },
    { event_type: "approval", payload: { act_report: plan, source: "approval_prepare" } },
    { event_type: "act", payload: { act_report: ran, source: "act_phase" } },
    { event_type: "trace_step", payload: { act_report: { summary: "not an act event" } } },
    { event_type: "act", payload: null },
  ])
  assert.equal(got.act, ran)
  assert.equal(got.approval, plan)
  assert.deepEqual(timelineReports([]), NO_TIMELINE)
})

test("an act event followed by a newer plan is a past run's, not this one's", () => {
  const plan: ActReport = { summary: "second run's plan" }
  const got = timelineReports([
    { event_type: "approval", payload: { act_report: { summary: "first run's plan" } } },
    { event_type: "act", payload: { act_report: { summary: "first run" } } },
    { event_type: "approval", payload: { act_report: plan } },
  ])
  assert.deepEqual(got, { act: null, approval: plan })
})

test("the act step's record wins and takes its bindings from live graph state", () => {
  const ran: ActReport = { aggregate_decision: "autonomous", live_results: [] }
  const live: ActReport = { aggregate_decision: "requires_approval" }
  const meta = { act_report: live, write_preconditions: [] }
  const src = value(reportSource({ status: "RUNNING", next: [], values: { metadata: meta } }, null, { act: ran, approval: null }))
  assert.equal(src.report, ran)
  assert.equal(src.stage, "act")
  assert.match(src.source, /act step's record.*bindings from live graph state/)
  assert.equal(src.metadata, meta)
})

test("graph state's report is read from values.metadata.act_report, where every writer keeps it", () => {
  // No writer sets a top-level `values.act_report`; reading it made every
  // incident fall back to the timeline (43 of 43 on the Codespace).
  const live: ActReport = { aggregate_decision: "requires_approval" }
  const meta = { act_report: live, write_preconditions: [] }
  const waiting = value(reportSource({ status: "WAITING_APPROVAL", values: { metadata: meta } }, null, NO_TIMELINE))
  assert.equal(waiting.report, live)
  assert.equal(waiting.metadata, meta)
  const topLevelOnly = { status: "RUNNING", values: { act_report: live } }
  assert.match(missing(reportSource(topLevelOnly, null, NO_TIMELINE)), /not reached the act step/)
})

test("graph state's copy says whether anything in it ran", () => {
  const live: ActReport = { aggregate_decision: "requires_approval" }
  const at = (status: string, next: string[]) =>
    value(reportSource({ status, next, values: { metadata: { act_report: live } } }, null, NO_TIMELINE))
  const paused = at("WAITING_APPROVAL", ["approval_gate"])
  assert.equal(paused.stage, "proposal")
  assert.match(paused.source, /put up for approval, before any result/)
  const acting = at("RUNNING", ["act_gate"])
  assert.equal(acting.stage, "proposal")
  assert.match(acting.source, /act step is running/)
  // act_gate replaces the copy when it finishes, or leaves the plan if it
  // fails; with no act event the page cannot tell which.
  const finished = at("RUNNING", [])
  assert.equal(finished.stage, "unconfirmed")
  assert.match(finished.source, /may be the plan as proposed rather than what ran/)
})

test("with graph state gone, the approval request's plan is explained as a plan", () => {
  const plan: ActReport = { aggregate_decision: "requires_approval" }
  const src = value(reportSource({ status: "NOT_STARTED", error: "no checkpoint" }, null, { act: null, approval: plan }))
  assert.equal(src.report, plan)
  assert.equal(src.stage, "proposal")
  assert.match(src.source, /approval request.*before any result/)
  assert.equal(src.metadata, null)
})

test("no act report anywhere says which source failed and how", () => {
  assert.match(missing(reportSource(null, "Not authenticated", NO_TIMELINE)), /\/status failed: Not authenticated/)
  assert.match(missing(reportSource({ status: "NOT_STARTED", error: "boom" }, null, NO_TIMELINE)), /no graph state.*boom/)
  assert.match(missing(reportSource({ status: "RUNNING", values: {} }, null, NO_TIMELINE)), /not reached the act step, or stopped before it/)
})

// ---------------------------------------------------------------- actions

test("a bound rollback shows its decision, probability against threshold, and both templates", () => {
  const [a] = actionWhys({
    action_reports: [
      {
        action_type: "rollback",
        target: "checkout",
        namespace: "meridian",
        decision: "autonomous",
        reversibility: "reversible",
        reason: "SEV3: reversible action within policy",
        confidence_calibrated: true,
        calibrated_action_probability: 0.93,
        minimum_autonomy_probability: 0.9,
        command: "kubectl rollout undo deployment/checkout",
        parameters: {
          rollback_binding: {
            deployment: "checkout",
            namespace: "meridian",
            expected_template_hash: HASH_A,
            expected_revision: 7,
            to_template_hash: HASH_B,
            to_revision: 6,
            observed_at: "2026-12-21T10:00:00Z",
          },
        },
      },
    ],
  })
  assert.deepEqual(value(a.decision), { raw: "autonomous", label: "ran on its own", tone: "ok" })
  assert.equal(value(a.reason), "SEV-3: reversible action within policy")
  assert.deepEqual(value(a.probability), { probability: 0.93, threshold: 0.9, meets: true })
  assert.match(value(a.reversibility), /^reversible/)
  assert.equal(a.binding.state, "bound")
  if (a.binding.state !== "bound") return
  assert.equal(a.binding.kind, "rollback")
  const facts = Object.fromEntries(a.binding.facts)
  assert.equal(facts["must still be on"], `${HASH_A.slice(0, 12)} (rev 7)`)
  assert.equal(facts["rolls back to"], `${HASH_B.slice(0, 12)} (rev 6)`)
  assert.equal(facts["deployment"], "checkout -n meridian")
  assert.equal(facts["checked at"], "2026-12-21 10:00 UTC")
  assert.equal(a.command, "kubectl rollout undo deployment/checkout")
})

test("a probability under its threshold is shown as below it, not hidden", () => {
  const [a] = actionWhys({
    action_reports: [
      { decision: "requires_approval", calibrated_action_probability: 0.71, minimum_autonomy_probability: 0.9 },
    ],
  })
  assert.equal(value(a.probability).meets, false)
  assert.deepEqual(value(a.decision), { raw: "requires_approval", label: "only with a person’s approval", tone: "warn" })
})

test("an uncalibrated run says why there is no probability and that self-reported confidence is not authorization", () => {
  const [a] = actionWhys({
    confidence_status: "uncalibrated",
    raw_action_confidence: 0.85,
    autonomy_blocked_reason: "too few supported cases in the calibration set",
    action_reports: [{ action_type: "restart", decision: "requires_approval", confidence_calibrated: false }],
  })
  const why = missing(a.probability)
  assert.match(why, /too few supported cases/)
  assert.match(why, /0\.85/)
  assert.match(why, /its own word is not enough/)
})

test("an escalation needs no probability and carries no binding", () => {
  const [a] = actionWhys({ action_reports: [{ action_type: "escalate", decision: "autonomous" }] })
  assert.match(missing(a.probability), /Not needed/)
  assert.equal(a.binding.state, "none")
})

test("an unbound write gives the binding step's reason", () => {
  const [a] = actionWhys({
    action_reports: [
      {
        action_type: "restart",
        decision: "requires_approval",
        parameters: { precondition: { unbound_reason: "the deployment's rollout is paused" } },
      },
    ],
  })
  assert.deepEqual(a.binding, { state: "unbound", reason: "the deployment's rollout is paused" })
})

test("template, replica and pod bindings each show what they hold the write to", () => {
  const whys = actionWhys({
    action_reports: [
      {
        parameters: {
          precondition: {
            deployment: "checkout",
            namespace: "meridian",
            expected_template_hash: HASH_A,
            expected_revision: 3,
            container: "checkout",
            prior_limits: { memory: "256Mi" },
          },
        },
      },
      { parameters: { precondition: { deployment: "checkout", namespace: "meridian", expected_replicas: 2 } } },
      {
        parameters: {
          precondition: {
            pod: "checkout-abc",
            namespace: "meridian",
            expected_uid: "0f0e-uid",
            owner: { kind: "ReplicaSet", name: "checkout-5d9" },
            phase: "Running",
            node: "node-1",
          },
        },
      },
    ],
  })
  const kinds = whys.map((w) => (w.binding.state === "bound" ? w.binding.kind : w.binding.state))
  assert.deepEqual(kinds, ["template", "replicas", "pod"])
  const facts = whys.map((w) => (w.binding.state === "bound" ? Object.fromEntries(w.binding.facts) : {}))
  assert.equal(facts[0]["limits before"], "memory=256Mi")
  assert.equal(facts[1]["must still have copies"], "2")
  assert.equal(facts[2]["owner"], "ReplicaSet/checkout-5d9")
  assert.equal(facts[2]["must still be pod ID"], "0f0e-uid")
})

test("with no binding in the action, the binding step's record is read by action index", () => {
  const whys = actionWhys(
    { action_reports: [{ action_type: "escalate" }, { action_type: "restart" }] },
    { write_preconditions: [{ action_index: 1, tool: "restart_deployment", bound: false, reason: "pod/x has no UID" }] },
  )
  assert.equal(whys[0].binding.state, "none")
  assert.deepEqual(whys[1].binding, { state: "unbound", reason: "pod/x has no UID" })
})

test("fields the gate did not record are named as missing", () => {
  const [a] = actionWhys({ action_reports: [{ action_type: "scale" }] })
  missing(a.decision)
  missing(a.reason)
  missing(a.reversibility)
  missing(a.probability)
})

test("a gate's reason writes a severity as the badge does", () => {
  const [a] = actionWhys({ action_reports: [{ action_type: "restart", reason: "SEV1: uncalibrated confidence cannot authorize mutation" }] })
  assert.equal(value(a.reason), "SEV-1: uncalibrated confidence cannot authorize mutation")
})

// ---------------------------------------------------------------- plan

test("a plan with no actions says why: the runbook gap first", () => {
  const p = planWhy({ plan_present: true, action_reports: [], runbook_gap: "no runbook covers OOMKilled for checkout" })
  assert.match(p.noActions ?? "", /No runbook prescribes a fix: no runbook covers OOMKilled/)
})

test("a severity rounded up for an unsure diagnosis says so", () => {
  const p = planWhy({ severity: "SEV3", policy_severity: "SEV2", unknown_telemetry: true, action_reports: [{}] })
  assert.match(value(p.severity), /SEV-2 \(measured SEV-3, rounded up/)
  assert.equal(p.unknownTelemetry, true)
  assert.equal(p.noActions, undefined)
})

test("a measured severity that differs from the alert's label is named beside it", () => {
  assert.equal(measuredSeverity("medium", { severity: "SEV4" }), "SEV-4")
  assert.equal(measuredSeverity("critical", { severity: "SEV2" }), "SEV-2")
  assert.equal(measuredSeverity("medium", { severity: "SEV3" }), undefined)
  assert.equal(measuredSeverity("medium", null), undefined)
  assert.equal(measuredSeverity("medium", { severity: "unknown" }), undefined)
})

// ---------------------------------------------------------------- probe

test("the probe shows after and threshold, and says the before reading was not kept", () => {
  const probe = value(
    probeWhy({
      verification: {
        status: "RESOLVED",
        current_value: 0.0123,
        threshold: 0.05,
        improvement_pct: 87.5,
        signal: "error_rate",
        promql: "sum(rate(...))",
      },
    }),
  )
  assert.match(missing(probe.before), /written before the reading was kept/)
  assert.equal(value(probe.after), "0.0123")
  assert.equal(value(probe.threshold), "0.05")
  assert.equal(probe.improvement, "87.5%")
  assert.equal(probe.promql, "sum(rate(...))")
})

test("a before reading the probe never took says so, unlike one an older report left out", () => {
  // Reports from before act_phase.reading_before_write: original_value null,
  // no original_reading.
  const probe = value(probeWhy({ verification: { status: "RESOLVED", original_value: null, current_value: 0.01, signal: "error_rate" } }))
  assert.match(missing(probe.before), /Not taken: this signal is read only after the write/)
})

test("the error-rate probe's before reading shows when it was read, or why it was not", () => {
  const taken = value(
    probeWhy({
      verification: {
        status: "RESOLVED",
        original_value: 0.4,
        current_value: 0.01,
        signal: "error_rate",
        original_reading: { value: 0.4, taken_at: "2026-12-21T10:02:09+00:00", promql: "q" },
      },
    }),
  )
  assert.match(value(taken.before), /^0\.4.* \(read 2026-12-21 10:02 UTC, before the write\)$/)

  const rejoined = value(
    probeWhy({
      verification: {
        status: "RESOLVED",
        original_value: null,
        current_value: 0.01,
        signal: "error_rate",
        original_reading: {
          value: null,
          taken_at: null,
          not_taken: "the act step re-entered a remediation already under way, so a reading now could follow the write",
        },
      },
    }),
  )
  assert.equal(
    missing(rejoined.before),
    "Not taken: the act step re-entered a remediation already under way, so a reading now could follow the write.",
  )
})

test("an alert probe glosses its readings and shows a before reading when one is recorded", () => {
  const probe = value(
    probeWhy({
      verification: {
        status: "RESOLVED",
        original_value: 1,
        current_value: 0,
        threshold: 1,
        signal: "alert_state",
        alert_name: "CheckoutErrors",
      },
    }),
  )
  assert.equal(probe.signal, "alert CheckoutErrors")
  assert.equal(value(probe.before), "1 (firing)")
  assert.equal(value(probe.after), "0 (clear)")
})

test("no probe says why: a failed probe, a halt, or nothing written", () => {
  assert.match(missing(probeWhy({ verification_error_type: "TimeoutError" })), /probe itself failed \(TimeoutError\)/)
  assert.match(missing(probeWhy({ remediation_halted: { reason: "incident_resolved" } })), /halted \(incident_resolved\)/)
  assert.match(missing(probeWhy({ live_results: [{ status: "REFUSED" }] })), /nothing was written/)
  assert.match(missing(probeWhy({ live_results: [{ status: "EXECUTED", action_type: "escalate" }] })), /notifications or reads/)
})

test("without an act report, or a live run, the probe claims nothing about writes", () => {
  // Seen on real data: an incident with no act report read "nothing was written".
  for (const r of [null, undefined]) {
    const why = missing(probeWhy(r))
    assert.match(why, /no act report/)
    assert.doesNotMatch(why, /nothing was written/)
  }
  assert.match(missing(probeWhy({ aggregate_decision: "requires_approval" })), /records no live run/)
})

test("a plan's missing probe claims nothing about writes", () => {
  const plan: ActReport = { aggregate_decision: "requires_approval" }
  assert.match(missing(probeWhy(plan, "proposal")), /No probe yet: this is the plan as proposed/)
  assert.match(missing(probeWhy(plan, "unconfirmed")), /cannot show whether a write ran/)
  // Only the act step writes a probe, so one in an unconfirmed copy is shown.
  const probed: ActReport = { verification: { status: "RESOLVED", signal: "alert_state", original_value: 1, current_value: 0 } }
  const shown = value(probeWhy(probed, "unconfirmed"))
  assert.deepEqual([shown.before, shown.after], [{ value: "1 (firing)" }, { value: "0 (clear)" }])
})

// ---------------------------------------------------------------- manifest

function job(id: string, incident: string | null, created: string, sha?: string): JobLite {
  return {
    id,
    incident_id: incident,
    created_at: created,
    run_manifest: sha
      ? {
          manifest_sha256: sha,
          comparable: false,
          non_comparable_reasons: ["working_tree_dirty"],
          manifest: {
            provenance: { code_sha: "3e216fcabcdef0123", working_tree_dirty: true },
            models: {
              routes: [
                { task_type: "diagnosis", provider: "anthropic", model_id: "claude-sonnet-5-5" },
                { task_type: "planning", provider: "anthropic", model_id: "claude-sonnet-5-5" },
                { task_type: "triage", provider: "anthropic", model_id: "claude-haiku-5-5" },
              ],
            },
          },
        }
      : null,
  }
}

test("the newest manifest among the incident's jobs is used, with its models grouped by route", () => {
  const m = value(
    manifestWhy(
      [
        job("j-old", "inc-1", "2026-12-20T10:00:00Z", "old".padEnd(64, "0")),
        job("j-new", "inc-1", "2026-12-21T10:00:00Z", "new".padEnd(64, "0")),
        job("j-none", "inc-1", "2026-12-21T11:00:00Z"),
        job("j-other", "inc-2", "2026-12-21T12:00:00Z", "oth".padEnd(64, "0")),
      ],
      null,
      "inc-1",
    ),
  )
  assert.equal(m.jobId, "j-new")
  assert.equal(m.runs, 3)
  assert.equal(m.comparable, false)
  assert.deepEqual(m.nonComparableReasons, ["working_tree_dirty"])
  assert.equal(m.dirty, true)
  assert.deepEqual(value(m.models), [
    { model: "anthropic/claude-sonnet-5-5", tasks: ["diagnosis", "planning"] },
    { model: "anthropic/claude-haiku-5-5", tasks: ["triage"] },
  ])
})

test("no manifest says why: a failed job list, no job, or a job that left none", () => {
  assert.match(missing(manifestWhy(null, "Cluster not found", "inc-1")), /Could not read the job list: Cluster not found/)
  assert.match(missing(manifestWhy([job("j", "inc-2", "2026-12-21T00:00:00Z")], null, "inc-1")), /No job/)
  assert.match(missing(manifestWhy([job("j", "inc-1", "2026-12-21T00:00:00Z")], null, "inc-1")), /left a run manifest/)
})

// ---------------------------------------------------------------- cost and trace

function metrics(over: Partial<AgentMetrics>): AgentMetrics {
  return { nodes: {}, total_runs: 0, total_errors: 0, total_ms: 0, ...over }
}

test("no saved summary and no live record is explained, not drawn as zero cost", () => {
  const c = costWhy(
    metrics({
      model_accounting: { complete: false, completeness_reasons: ["no_model_calls_recorded"], calls: 0, cost_usd: null, tokens: null },
      trace_completeness: { complete: false, completeness_reasons: ["root_trace_not_recorded"], cost_usd: null, tokens: null },
      evidence_source: { kind: "none" },
      spend_ledger: { available: true, incident_spent_usd: 0.42, incident_calls: 9 },
    }),
    null,
  )
  for (const f of [c.traceCost, c.tokens, c.calls]) {
    assert.match(missing(f), /No run of this incident saved a summary, and this API process holds no live record of one/)
  }
  assert.equal(value(c.ledger), "$0.4200 over 9 call(s)")
})

test("no model calls reads by source: the saved summary, or the live recorder so far", () => {
  const empty = { complete: false, completeness_reasons: ["no_model_calls_recorded"], calls: 0 }
  const saved = costWhy(metrics({ model_accounting: empty, evidence_source: { kind: "job_record", job_id: "j" } }), null)
  assert.equal(missing(saved.calls), "The summary the run saved holds no model calls.")
  const live = costWhy(metrics({ model_accounting: empty, evidence_source: { kind: "live_recorder" } }), null)
  assert.equal(missing(live.calls), "This API process has recorded no model calls for the run yet.")
})

test("the figures name their source: live recorders, a saved job summary, or nothing", () => {
  assert.match(missing(evidenceWhy(null, "Incident not found").source), /Incident not found/)
  assert.match(missing(evidenceWhy(metrics({}), null).source), /did not say where/)
  assert.match(missing(evidenceWhy(metrics({ evidence_source: { kind: "none" } }), null).source), /No run of this incident saved/)

  const live = evidenceWhy(metrics({ evidence_source: { kind: "live_recorder", root_trace_id: "rt" } }), null)
  assert.equal(value(live.source), "live: this API process's recorders")

  const saved = evidenceWhy(
    metrics({
      evidence_source: {
        kind: "job_record",
        job_id: "c3f327f7-aaaa-bbbb-cccc-000000000000",
        job_status: "completed",
        column: "result",
        created_at: "2026-12-21T11:00:00+00:00",
        completed_at: "2026-12-21T11:06:30+00:00",
        accounting_scope: "whole_run",
        resumed_after_approval: true,
        newer_jobs_without_record: 0,
      },
    }),
    null,
  )
  assert.equal(value(saved.source), "saved on job c3f327f7 (completed), completed 2026-12-21 11:06 UTC")
  assert.match(saved.notes[0].text, /holds no live trace of the run: it has restarted since/)
  assert.deepEqual(saved.notes.slice(1), [{ text: "Includes the part of the run the approval resumed.", tone: "ok" }])

  const failed = evidenceWhy(
    metrics({
      evidence_source: {
        kind: "job_record",
        job_id: "deadbeef-0000",
        job_status: "failed",
        column: "last_error",
        created_at: "2026-12-21T09:00:00Z",
        completed_at: null,
        accounting_scope: "split_at_approval",
        newer_jobs_without_record: 2,
      },
    }),
    null,
  )
  assert.equal(value(failed.source), "saved on job deadbeef when the run failed, created 2026-12-21 09:00 UTC")
  assert.deepEqual(
    failed.notes.slice(1).map((n) => [n.tone, n.text.slice(0, 40)]),
    [
      ["warn", "2 newer jobs of this incident saved no s"],
      ["warn", "A restart between the plan and its appro"],
    ],
  )
})

test("a run split at approval adds its halves and shows each", () => {
  const c = costWhy(
    metrics({
      model_accounting: { complete: true, calls: 5, cost_usd: 0.3, tokens: { total: 9000 } },
      trace_completeness: { complete: true, cost_usd: 0.3, cost_bound: "exact", tokens: { total: 9000 } },
      after_approval: {
        model_accounting: { complete: true, calls: 1, cost_usd: 0.02, tokens: { total: 700 }, fallbacks: [{ from: "a", to_model: "b" }] },
        trace_completeness: null,
      },
      evidence_source: { kind: "job_record", accounting_scope: "split_at_approval" },
    }),
    null,
  )
  assert.equal(value(c.calls), "6 (5 before approval + 1 after)")
  assert.equal(value(c.traceCost), "$0.3200, exact, split at approval: $0.3000 before + $0.0200 after")
  assert.equal(value(c.tokens), "9,700 (split at approval: 9,000 before + 700 after)")
  assert.deepEqual(c.fallbacks, ["a → b"])

  const partial = costWhy(
    metrics({
      model_accounting: { complete: true, calls: 5, cost_usd: 0.3, tokens: { total: 9000 } },
      after_approval: { model_accounting: { complete: false, calls: 1, completeness_reasons: ["c9:trace_not_finalized"] } },
    }),
    null,
  )
  assert.equal(
    missing(partial.traceCost),
    "Not known in full: split at approval, before $0.3000; after not known, model accounting is incomplete (c9:trace_not_finalized).",
  )
  assert.match(missing(partial.tokens), /one half of the run split at approval/)
})

test("a complete trace cost is exact or a floor, with its pricing source and tokens", () => {
  const exact = costWhy(
    metrics({
      model_accounting: { complete: true, calls: 4, cost_usd: 0.31, cost_sources: ["provider"] },
      trace_completeness: {
        complete: true,
        cost_usd: 0.31,
        cost_bound: "exact",
        cost_sources: ["provider"],
        tokens: { input: 12000, output: 800, total: 12800, cache_read: 9000 },
      },
    }),
    null,
  )
  assert.equal(value(exact.traceCost), "$0.3100, exact, priced by provider")
  assert.equal(value(exact.tokens), "12,800 (12,000 in, 800 out, 9,000 cache read)")
  assert.equal(value(exact.calls), "4")
  assert.match(missing(exact.ledger), /Not returned/)

  const floor = costWhy(
    metrics({
      model_accounting: { complete: true, calls: 2, cost_usd: 1.5 },
      trace_completeness: { complete: false, cost_usd: 1.5, cost_bound: "lower_bound", unfinished_model_calls: 1 },
    }),
    null,
  )
  assert.match(value(floor.traceCost), /^\$1\.50, a floor: 1 call\(s\) were cut off/)
})

test("incomplete accounting names its reasons; an unreadable ledger says so", () => {
  const c = costWhy(
    metrics({
      model_accounting: { complete: false, calls: 3, completeness_reasons: ["t1:trace_not_finalized"], cost_usd: null },
      spend_ledger: { available: false, error: "ConnectionError" },
    }),
    null,
  )
  assert.match(missing(c.traceCost), /incomplete \(t1:trace_not_finalized\)/)
  assert.match(missing(c.ledger), /could not be read \(ConnectionError\)/)
})

test("a failed /agent-metrics fetch marks every run figure missing with the error", () => {
  const c = costWhy(null, "Incident not found")
  for (const f of [c.calls, c.traceCost, c.ledger, c.tokens]) assert.match(missing(f), /Incident not found/)
  assert.match(missing(completenessWhy(null, "Incident not found").complete), /Incident not found/)
})

test("trace completeness lists its reasons in plain words, keeping the codes", () => {
  const t = completenessWhy(
    metrics({
      trace_completeness: {
        complete: false,
        spans: 11,
        error_spans: 1,
        root_trace_id: "rt-1",
        completeness_reasons: ["missing_span:verification", "missing_attribute:policy:decision", "root_span_not_finalized"],
      },
    }),
    null,
  )
  assert.equal(value(t.complete), false)
  assert.equal(t.spans, 11)
  assert.deepEqual(
    t.reasons.map((r) => r.text),
    [
      "No verification span was recorded.",
      "The policy span is missing its decision attribute.",
      "The run is still going, or stopped without closing its trace.",
    ],
  )
  assert.deepEqual(t.reasons.map((r) => r.code)[0], "missing_span:verification")
  assert.equal(value(completenessWhy(metrics({ trace_completeness: { complete: true, completeness_reasons: [] } }), null).complete), true)
})

test("an unknown reason code passes through rather than vanishing", () => {
  assert.equal(describeReason("some_new_reason"), "some new reason")
  assert.match(describeReason("root_trace_not_recorded"), /saved a trace summary, and this API process holds no live trace/)
})

// ---------------------------------------------------------------- approval

const REQ_A = "11111111-1111-1111-1111-111111111111"
const REQ_B = "22222222-2222-2222-2222-222222222222"
const PLAN_HASH = "c".repeat(64)
const OTHER_HASH = "d".repeat(64)

function record(over: Partial<ApprovalRecord> = {}): ApprovalRecord {
  return {
    id: REQ_A,
    action_hash: PLAN_HASH,
    status: "pending",
    effective_status: "pending",
    approver_user_id: null,
    approver: null,
    created_at: "2026-12-21T12:00:00Z",
    expires_at: "2026-12-21T12:30:00+00:00",
    decided_at: null,
    ...over,
  }
}

function src(report: ActReport, metadata: Record<string, unknown> | null = null): Field<ReportSource> {
  return { value: { report, stage: "act", source: "test", metadata } }
}

test("times read as minutes in UTC, and a non-time passes through", () => {
  assert.equal(fmtTime("2026-12-21T12:30:45+00:00"), "2026-12-21 12:30 UTC")
  assert.equal(fmtTime("2026-12-21T14:30:00+02:00"), "2026-12-21 12:30 UTC")
  assert.equal(fmtTime("soon"), "soon")
  assert.equal(fmtTime(null), "")
})

test("the act report's approval wins: act_gate copies it in only on a hash match", () => {
  const report: ActReport = { approval: { status: "approved", approval_request_id: REQ_A, action_hash: PLAN_HASH } }
  const link = approvalLink(src(report, { pending_approval: { approval_request_id: REQ_B } }), [
    { event_type: "approval", payload: { approval_request_id: REQ_B } },
  ])
  assert.deepEqual(link, { id: REQ_A, hash: PLAN_HASH, via: "act_report", approvedInGraph: true })
})

test("graph state's pending request names the latest plan; a stale metadata.approval only confirms", () => {
  const stale = approvalLink(
    src({}, {
      pending_approval: { approval_request_id: REQ_B, action_hash: PLAN_HASH },
      approval: { status: "approved", approval_request_id: REQ_A, action_hash: OTHER_HASH },
    }),
    [],
  )
  assert.deepEqual(stale, { id: REQ_B, hash: PLAN_HASH, via: "graph", approvedInGraph: false })
  const accepted = approvalLink(
    src({}, {
      pending_approval: { approval_request_id: REQ_B, action_hash: PLAN_HASH },
      approval: { status: "approved", approval_request_id: REQ_B, action_hash: PLAN_HASH },
    }),
    [],
  )
  assert.equal(accepted?.approvedInGraph, true)
})

test("with graph state gone, the latest approval event names the request", () => {
  const link = approvalLink({ missing: "no report" }, [
    { event_type: "approval", payload: { approval_request_id: REQ_A } },
    { event_type: "act", payload: { approval_request_id: "not-an-approval-event" } },
    { event_type: "approval", payload: { approval_request_id: REQ_B, action_hash: PLAN_HASH } },
  ])
  assert.deepEqual(link, { id: REQ_B, hash: PLAN_HASH, via: "timeline", approvedInGraph: false })
  assert.equal(approvalLink({ missing: "no report" }, []), null)
})

test("approval records: an error, loading and none each say why", () => {
  assert.match(missing(approvalsWhy(null, "503 down", null).rows), /Could not read the approval records: 503 down/)
  assert.match(missing(approvalsWhy(null, null, null).rows), /Loading/)
  const none = approvalsWhy([], null, null)
  assert.match(missing(none.rows), /No plan for this incident opened an approval request/)
  assert.equal(none.orphan, undefined)
})

test("an approved request names its approver and when it was decided", () => {
  const [row] = value(
    approvalsWhy(
      [
        record({
          status: "approved",
          effective_status: "approved",
          approver_user_id: "u1",
          approver: { id: "u1", email: "oncall@example.com", full_name: "On Call" },
          decided_by: "human",
          decided_at: "2026-12-21T12:05:00Z",
        }),
      ],
      null,
      null,
    ).rows,
  )
  assert.deepEqual(row.status, { label: "approved", tone: "ok" })
  assert.equal(value(row.approver), "On Call (oncall@example.com)")
  assert.equal(value(row.closed), "2026-12-21 12:05 UTC")
  assert.equal(row.requested, "2026-12-21 12:00 UTC")
  assert.equal(row.expires, "2026-12-21 12:30 UTC")
  assert.equal(row.hash, PLAN_HASH)
  assert.equal(row.link, undefined)
})

test("a pending request past its window reads expired and says it was never marked", () => {
  const [row] = value(approvalsWhy([record({ effective_status: "expired" })], null, null).rows)
  assert.deepEqual(row.status, { label: "expired", tone: "neutral" })
  assert.match(missing(row.closed), /Never marked: the window closed at 2026-12-21 12:30 UTC/)
  assert.match(missing(row.approver), /lapsed/)
})

test("a harness approval says so, not the admin account it signed in as", () => {
  const approved = (over: Partial<ApprovalRecord>) =>
    value(
      approvalsWhy(
        [
          record({
            status: "approved",
            effective_status: "approved",
            approver_user_id: "u1",
            approver: { id: "u1", email: "oncall@example.com", full_name: "On Call" },
            decided_at: "2026-12-21T12:05:00Z",
            ...over,
          }),
        ],
        null,
        null,
      ).rows,
    )[0]
  assert.equal(
    value(approved({ decided_by: "harness" }).approver),
    "Benchmark harness, signed in as On Call (oncall@example.com)",
  )
  // Decided before the marker was kept: neither a person nor the harness is claimed.
  assert.match(value(approved({ decided_by: null }).approver), /On Call .*not recorded/)
  assert.match(
    value(approved({ decided_by: "harness", approver: null, approver_user_id: null }).approver),
    /^Benchmark harness;/,
  )
})

test("an open request has no approver and is still open", () => {
  const [row] = value(approvalsWhy([record()], null, null).rows)
  assert.deepEqual(row.status, { label: "awaiting approval", tone: "warn" })
  assert.equal(missing(row.approver), "Nobody yet.")
  assert.equal(missing(row.closed), "Still open.")
})

test("a stored expiry shows when it was marked; a deleted approver is said, not blank", () => {
  const [expired, orphaned] = value(
    approvalsWhy(
      [
        record({ status: "expired", effective_status: "expired", decided_at: "2026-12-21T12:31:00Z" }),
        record({ id: REQ_B, status: "approved", effective_status: "approved", decided_at: "2026-12-21T12:01:00Z" }),
      ],
      null,
      null,
    ).rows,
  )
  assert.equal(value(expired.closed), "marked expired 2026-12-21 12:31 UTC")
  assert.match(missing(orphaned.approver), /account was deleted/)
})

test("an approver id outside the organization is named by id, not dropped", () => {
  const [row] = value(
    approvalsWhy([record({ status: "approved", effective_status: "approved", approver_user_id: "abcdef12-3456" })], null, null)
      .rows,
  )
  assert.match(missing(row.approver), /User abcdef12, no longer in this organization/)
})

test("the request the run names is marked, and how it is bound is said", () => {
  const records = [record({ id: REQ_B }), record()]
  const verified = value(
    approvalsWhy(records, null, { id: REQ_A, hash: PLAN_HASH, via: "act_report", approvedInGraph: true }).rows,
  )
  assert.equal(verified[0].link, undefined)
  assert.equal(verified[1].link?.tone, "ok")
  assert.match(verified[1].link?.text ?? "", /recomputed its hash before writing/)
  const graph = value(approvalsWhy(records, null, { id: REQ_B, hash: null, via: "graph", approvedInGraph: true }).rows)
  assert.match(graph[0].link?.text ?? "", /gate accepted the approval/)
  const timeline = value(approvalsWhy(records, null, { id: REQ_B, hash: null, via: "timeline", approvedInGraph: false }).rows)
  assert.match(timeline[0].link?.text ?? "", /timeline's approval event/)
})

test("a hash that differs from the record's is a warning, whatever names it", () => {
  const [row] = value(
    approvalsWhy([record()], null, { id: REQ_A, hash: OTHER_HASH, via: "act_report", approvedInGraph: true }).rows,
  )
  assert.equal(row.link?.tone, "warn")
  assert.match(row.link?.text ?? "", /different hash \(dddddddddddd…\)/)
})

test("a request the run names but the table lacks is reported", () => {
  const link = { id: REQ_B, hash: null, via: "timeline" as const, approvedInGraph: false }
  assert.match(approvalsWhy([record()], null, link).orphan ?? "", /names approval request 22222222, but this incident has no record/)
  const empty = approvalsWhy([], null, link)
  assert.ok(empty.orphan)
  missing(empty.rows)
})

// ------------------------------------------------------ severity readings

test("an unknown severity input is named, not shown as zero", () => {
  const rows = value(
    severityEvidenceWhy({
      severity_evidence: [
        { field: "error_rate", value: 0.24, source: "metrics_agent:q", observed_at: "2026-12-21T12:00:00Z", unknown: false },
        { field: "slo_breached", value: false, source: "metrics_agent:s", observed_at: "", unknown: false },
        { field: "affected_pods", value: null, source: "not_measured", observed_at: "", unknown: true },
        { field: "saturation", value: null, source: "" },
      ],
    }),
  )
  assert.equal(value(rows[0].value), "0.24")
  assert.equal(rows[0].observed, "2026-12-21 12:00 UTC")
  assert.equal(value(rows[1].value), "no")
  assert.match(missing(rows[2].value), /Unknown/)
  assert.match(missing(rows[3].value), /No value/)
  assert.equal(rows[3].source, "source not recorded")
})

test("no severity readings is said two ways: not recorded, and none listed", () => {
  assert.match(missing(severityEvidenceWhy({})), /Not recorded/)
  assert.match(missing(severityEvidenceWhy({ severity_evidence: [] })), /no readings/)
})

// ------------------------------------------------------------- hypotheses

const ranked = (extra: Record<string, unknown> = {}) => ({
  event_type: "hypotheses",
  created_at: "2026-12-21T12:00:00Z",
  payload: {
    status: "ranked",
    alternatives_reported: true,
    ranking: [
      { rank: 1, hypothesis: "bad deploy", confidence: 0.8, reasoning: "timing", affected_service: "checkout" },
      { rank: 2, hypothesis: "database", confidence: null, why_ranked_lower: null },
    ],
    ...extra,
  },
})

test("every reflection keeps its own ranking, in order", () => {
  const got = value(
    hypothesesWhy([
      ranked({ reinvestigating: ["logs_agent"], unknowns: ["traffic"], decisive_unknowns: ["who sends it"] }),
      ranked(),
    ]),
  )
  assert.deepEqual(got.map((r) => r.label), ["reflection 1 of 2", "reflection 2 of 2"])
  const [first, second] = value(got[0].ranking)
  assert.equal(value(first.confidence), "0.8")
  assert.equal(value(first.why), "timing")
  assert.match(missing(second.confidence), /not given/)
  assert.match(missing(second.why), /gave no reason/)
  assert.deepEqual(got[0].unknowns, [
    { text: "who sends it", decisive: true },
    { text: "traffic", decisive: false },
  ])
  assert.match(got[0].notes[0].text, /logs_agent/)
  assert.deepEqual(got[1].notes, [])
})

test("each source says whether the agent really read it", () => {
  const evidence = [
    { claim: "a", source: "prometheus", reference: "up", check: "matched" },
    { claim: "b", source: "loki", reference: "x", check: "unmatched" },
    { claim: "from an older run", source: "loki", reference: "y" },
  ]
  const [r] = value(hypothesesWhy([ranked({ evidence, evidence_check: "checked" })]))
  assert.deepEqual(r.evidence.map((e) => e.check?.ok), [true, false, undefined])
  assert.deepEqual(r.notes, [])
  const [u] = value(hypothesesWhy([ranked({ evidence: [], evidence_check: "unchecked" })]))
  assert.match(u.notes[0].text, /could not be checked/)
})

test("no alternatives weighed differs from no list returned", () => {
  const one = { ranking: [{ rank: 1, hypothesis: "bad deploy" }] }
  const note = (extra: Record<string, unknown>) => value(hypothesesWhy([ranked({ ...one, ...extra })]))[0].notes
  assert.match(note({ alternatives_reported: true })[0].text, /reported weighing no alternative/)
  assert.match(note({ alternatives_reported: false })[0].text, /not known/)
  assert.match(note({ alternatives_reported: false, output_cut_off: true })[1].text, /cut off/)
})

test("a failed, empty or unreadable reflection shows no hypothesis", () => {
  const why = (payload: unknown) =>
    missing(value(hypothesesWhy([{ event_type: "hypotheses", payload }]))[0].ranking)
  assert.match(why({ status: "failed", error_type: "TimeoutError" }), /TimeoutError/)
  assert.match(why({ status: "no_findings" }), /nothing to rank/)
  assert.match(why(null), /could not be read/)
})

test("an older run shows its final hypothesis and says no ranking was stored", () => {
  const [only] = value(hypothesesWhy([{ event_type: "summary", payload: { hypothesis: "bad deploy", confidence: 0.7 } }]))
  assert.equal(value(only.ranking)[0].hypothesis, "bad deploy")
  assert.match(only.notes[0].text, /stored no ranking/)
  assert.match(missing(hypothesesWhy([{ event_type: "summary", payload: {} }])), /No reflection/)
})

// --------------------------------------------------------------- learning

const from = (stage: ReportSource["stage"], report: ActReport): Field<ReportSource> => ({
  value: { report, stage, source: "test", metadata: null },
})

test("each learned artifact says what became of it and why", () => {
  const rows = value(
    learningWhy(
      from("act", {
        learning_outcomes: {
          skill: { outcome: "not_stored", reason: "writes are switched off", reference: null },
          runbook: { outcome: "stored", reason: "ok", reference: "https://notion.test/p" },
        },
      }),
    ),
  )
  const [skill, memory, runbook] = rows
  assert.equal(value(skill.outcome).reason, "writes are switched off")
  assert.match(missing(memory.outcome), /Not recorded/)
  assert.equal(value(runbook.outcome).href, "https://notion.test/p")
})

test("only an https reference becomes a link", () => {
  const [skill] = value(
    learningWhy(from("act", { learning_outcomes: { skill: { outcome: "stored", reason: "x", reference: "javascript:alert(1)" } } })),
  )
  assert.equal(value(skill.outcome).href, undefined)
})

test("learning is missing for a plan, an old report and no report, each for its own reason", () => {
  assert.match(missing(learningWhy(from("proposal", { learning_outcomes: {} }))), /act step has not finished/)
  assert.match(missing(learningWhy(from("act", {}))), /does not record/)
  assert.match(missing(learningWhy({ missing: "gone" })), /Without an act report/)
})

// ---------------------------------------------------- specialist evidence

const ARTIFACT: EvidenceArtifact = {
  id: "a1",
  kind: "specialist_trace",
  source: "metrics_agent",
  schema_version: 1,
  content_sha256: HASH_A,
  byte_count: 2048,
  stored_byte_count: 700,
  created_at: "2026-12-21T12:00:00Z",
}

test("an artifact carries what its finding said about the run", () => {
  const got = specialistEvidenceWhy(
    [ARTIFACT],
    null,
    [
      {
        event_type: "finding",
        payload: {
          agent_name: "metrics_agent",
          evidence_artifact_ref: { artifact_id: "a1" },
          tool_failures: [{ tool: "q" }],
          specialist_turn_budget: { turns: 8, limit: 8, exhausted: true },
        },
      },
    ],
    null,
  )
  const [row] = value(got.rows)
  assert.equal(row.agent, "metrics")
  assert.equal(row.size, "2.0 KB")
  assert.deepEqual(row.notes, ["1 tool call failed", "used all 8 turns"])
  assert.deepEqual(got.unbacked, [])
})

test("a finding without a transcript is named, with the storage error when known", () => {
  const events = [
    { event_type: "finding", payload: { agent_name: "logs_agent" } },
    { event_type: "finding", payload: { agent_name: "github_agent" } },
  ]
  const got = specialistEvidenceWhy([], null, events, { evidence_artifact_errors: { logs_agent: "OSError" } })
  assert.match(missing(got.rows), /No specialist transcript/)
  assert.match(got.unbacked[0], /logs.*saving it failed: OSError/)
  assert.match(got.unbacked[1], /github.*why was not recorded/)
})

test("an evidence list that failed to load is not an empty one", () => {
  assert.match(missing(specialistEvidenceWhy(null, "403", [], null).rows), /could not be read: 403/)
  assert.match(missing(specialistEvidenceWhy(null, null, [], null).rows), /Loading/)
  const stale = specialistEvidenceWhy([ARTIFACT], "timeout", [], null)
  assert.equal(value(stale.rows).length, 1)
  assert.match(stale.unbacked[0], /out of date/)
})

test("a run with no reflection event takes its reasoning from graph state", () => {
  const state = { values: { reflector_analysis: { hypothesis: "bad deploy", confidence: 0.8, reasoning: "errors began with release 24", alternative_hypotheses: [{ hypothesis: "provider down", why_ranked_lower: "provider was up" }] } } }
  const got = hypothesesWhy([], state as never)
  assert.ok("value" in got)
  const ranking = got.value[0].ranking
  assert.ok("value" in ranking)
  assert.deepEqual(ranking.value.map((r) => [r.hypothesis, r.why]), [
    ["bad deploy", { value: "errors began with release 24" }],
    ["provider down", { value: "provider was up" }],
  ])
})

test("an older report says why nothing was learned, and a silent one is not read as nothing", () => {
  const read = (r: object) => learningWhy({ value: { report: r, source: "x" } } as never)
  const got = read({ stored_incident_memory: null, learning_eligibility: { eligible_for_success: false, reasons: ["the action was not confirmed"] } })
  assert.ok("value" in got)
  assert.equal(got.value.length, 3)
  assert.match(JSON.stringify(got.value[0].outcome), /not stored.*Here the action was not confirmed/)
  assert.ok("missing" in read({}))
})

test("the severity rule reads as sentences, and an unknown shape is kept whole", () => {
  assert.deepEqual(severityPoints("impact=0.92(high) × urgency=0.57(medium) → SEV2; policy escalated to SEV1 (diagnosis confidence is uncalibrated)"), [
    "Impact is high (0.92) and urgency is medium (0.57), which makes it SEV-2.",
    "Raised to SEV-1 by rule: diagnosis confidence is uncalibrated.",
  ])
  assert.deepEqual(severityPoints("impact=0.32(low) × urgency=0.09(low) → SEV4; memory at 36% of its limit, reaching it in ~1341s raises it to SEV2; policy escalated to SEV1 (diagnosis confidence is uncalibrated); partial unknown fields present"), [
    "Impact is low (0.32) and urgency is low (0.09), which makes it SEV-4.",
    "Memory at 36% of its limit, reaching it in ~1341s raises it to SEV-2.",
    "Raised to SEV-1 by rule: diagnosis confidence is uncalibrated.",
    "Some of the readings were missing.",
  ])
  assert.deepEqual(severityPoints("something else"), ["something else"])
})

test("a plan's reasons name the specialists as the page does and cite earlier incidents", () => {
  const PAST = "4ffb4f80-09d1-46e7-af03-f9c86b81b850"
  const SELF = "ca0e8161-60e0-44a0-988a-e19243ce89e6"
  const read = (reasoning: unknown) =>
    planReasons({ plan: { reasoning }, visible_queue: ["metrics_agent", "logs_agent"], specialist_labels: ["Prometheus Specialist", "Loki Specialist"] }, SELF)
  assert.deepEqual(read(`metrics_agent and logs_agent go first. Past incident ${PAST} (98% similar) was a rollback; ${PAST} is not ${SELF}.`), {
    text: "Prometheus Specialist and Loki Specialist go first. Past incident 4ffb4f80 (98% similar) was a rollback; 4ffb4f80 is not ca0e8161.",
    earlier: [PAST],
  })
  assert.deepEqual(read('x{service=\\"a\\"} rose \\u2014 check it'), { text: 'x{service="a"} rose \u2014 check it', earlier: [] })
  for (const none of [undefined, "", 3]) assert.equal(read(none), null)
  assert.equal(planReasons(null, SELF), null)
  assert.equal(planReasons({ plan: { reasoning: "kept as written: logs_agent" } }, SELF)?.text, "kept as written: logs_agent")
})
