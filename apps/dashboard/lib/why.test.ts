// Run: `npm test` (node --test; Node 24 strips the types itself).
import { test } from "node:test"
import assert from "node:assert/strict"
import type { ActReport, AgentMetrics, Field, JobLite } from "./why.ts"
import {
  actionWhys,
  completenessWhy,
  costWhy,
  describeReason,
  manifestWhy,
  planWhy,
  probeWhy,
  reportSource,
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

test("live graph state wins over the timeline copy and brings the binding metadata", () => {
  const live: ActReport = { aggregate_decision: "autonomous" }
  const src = value(
    reportSource(
      { status: "RUNNING", values: { act_report: live, metadata: { write_preconditions: [] } } },
      null,
      { aggregate_decision: "blocked" },
    ),
  )
  assert.equal(src.report, live)
  assert.match(src.source, /live graph state/)
  assert.deepEqual(src.metadata, { write_preconditions: [] })
})

test("with graph state gone, the timeline's act event is explained instead", () => {
  const timeline: ActReport = { aggregate_decision: "requires_approval" }
  const src = value(reportSource({ status: "NOT_STARTED", error: "no checkpoint" }, null, timeline))
  assert.equal(src.report, timeline)
  assert.match(src.source, /timeline/)
  assert.equal(src.metadata, null)
})

test("no act report anywhere says which source failed and how", () => {
  assert.match(missing(reportSource(null, "Not authenticated", null)), /\/status failed: Not authenticated/)
  assert.match(missing(reportSource({ status: "NOT_STARTED", error: "boom" }, null, null)), /no graph state.*boom/)
  assert.match(missing(reportSource({ status: "RUNNING", values: {} }, null, null)), /not reached the act step, or stopped before it/)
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
  assert.equal(value(a.reason), "SEV3: reversible action within policy")
  assert.deepEqual(value(a.probability), { probability: 0.93, threshold: 0.9, meets: true })
  assert.match(value(a.reversibility), /^reversible/)
  assert.equal(a.binding.state, "bound")
  if (a.binding.state !== "bound") return
  assert.equal(a.binding.kind, "rollback")
  const facts = Object.fromEntries(a.binding.facts)
  assert.equal(facts["expects template"], `${HASH_A.slice(0, 12)} (rev 7)`)
  assert.equal(facts["rolls back to"], `${HASH_B.slice(0, 12)} (rev 6)`)
  assert.equal(facts["deployment"], "checkout -n meridian")
  assert.equal(facts["observed"], "2026-12-21T10:00:00Z")
  assert.equal(a.command, "kubectl rollout undo deployment/checkout")
})

test("a probability under its threshold is shown as below it, not hidden", () => {
  const [a] = actionWhys({
    action_reports: [
      { decision: "requires_approval", calibrated_action_probability: 0.71, minimum_autonomy_probability: 0.9 },
    ],
  })
  assert.equal(value(a.probability).meets, false)
  assert.deepEqual(value(a.decision), { raw: "requires_approval", label: "held for approval", tone: "warn" })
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
  assert.match(why, /does not accept a self-reported confidence/)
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
  assert.equal(facts[0]["prior limits"], "memory=256Mi")
  assert.equal(facts[1]["expects replicas"], "2")
  assert.equal(facts[2]["owner"], "ReplicaSet/checkout-5d9")
  assert.equal(facts[2]["expects UID"], "0f0e-uid")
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

// ---------------------------------------------------------------- plan

test("a plan with no actions says why: the runbook gap first", () => {
  const p = planWhy({ plan_present: true, action_reports: [], runbook_gap: "no runbook covers OOMKilled for checkout" })
  assert.match(p.noActions ?? "", /No runbook prescribes a fix: no runbook covers OOMKilled/)
})

test("a severity rounded up for an unsure diagnosis says so", () => {
  const p = planWhy({ severity: "SEV3", policy_severity: "SEV2", unknown_telemetry: true, action_reports: [{}] })
  assert.match(value(p.severity), /SEV2 \(measured SEV3, rounded up/)
  assert.equal(p.unknownTelemetry, true)
  assert.equal(p.noActions, undefined)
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
  assert.match(missing(probe.before), /keeps only the probe's last reading/)
  assert.equal(value(probe.after), "0.0123")
  assert.equal(value(probe.threshold), "0.05")
  assert.equal(probe.improvement, "87.5%")
  assert.equal(probe.promql, "sum(rate(...))")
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

test("an empty in-memory recorder is explained, not drawn as zero cost", () => {
  const c = costWhy(
    metrics({
      model_accounting: { complete: false, completeness_reasons: ["no_model_calls_recorded"], calls: 0, cost_usd: null, tokens: null },
      trace_completeness: { complete: false, completeness_reasons: ["root_trace_not_recorded"], cost_usd: null, tokens: null },
      spend_ledger: { available: true, incident_spent_usd: 0.42, incident_calls: 9 },
    }),
    null,
  )
  assert.match(missing(c.traceCost), /in memory/)
  assert.match(missing(c.tokens), /in memory/)
  assert.match(missing(c.calls), /in memory/)
  assert.equal(value(c.ledger), "$0.4200 over 9 call(s)")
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
  assert.equal(value(exact.traceCost), "$0.3100 · exact · priced by provider")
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
  assert.match(value(floor.traceCost), /^\$1\.50 · a floor: 1 call\(s\) were cut off/)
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
  assert.match(describeReason("root_trace_not_recorded"), /in memory/)
})
