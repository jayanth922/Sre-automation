"use client"

import type { ReactNode } from "react"
import Link from "next/link"
import {
  type ActionWhy,
  type AgentMetrics,
  type ApprovalLink,
  type ApprovalRecord,
  type ApprovalsWhy,
  type Binding,
  type Field,
  type JobLite,
  type ReportSource,
  actionWhys,
  approvalsWhy,
  completenessWhy,
  costWhy,
  evidenceWhy,
  fmtNum,
  isMissing,
  manifestWhy,
  planWhy,
  probeWhy,
} from "@/lib/why"

/** A value, or the reason it is absent, in place of the value. */
function F<T>({ f, show }: { f: Field<T>; show?: (v: T) => ReactNode }) {
  if (isMissing(f)) return <span className="na">{f.missing}</span>
  return <>{show ? show(f.value) : String(f.value)}</>
}

function BindingView({ b }: { b: Binding }) {
  if (b.state === "none") return <span className="na">{b.note}</span>
  if (b.state === "unbound") {
    return (
      <>
        <span className="sx-badge warn">unbound</span> <span className="warnc">{b.reason}</span>
        <div className="na">The executor refuses an unbound write, so this action cannot run as planned.</div>
      </>
    )
  }
  return (
    <>
      <span className="sx-badge ok">bound</span> to the {b.kind} state it observed; drift refuses the write
      <ul className="facts">
        {b.facts.map(([k, v]) => (
          <li key={k}>
            <span className="fk">{k}</span> {v}
          </li>
        ))}
      </ul>
    </>
  )
}

function ActionCard({ a }: { a: ActionWhy }) {
  return (
    <div className="sx-action" style={{ marginBottom: 10 }}>
      <div className="at">
        {isMissing(a.decision) ? (
          <span className="sx-badge neutral">no decision</span>
        ) : (
          <span className={`sx-badge ${a.decision.value.tone}`}>{a.decision.value.label}</span>
        )}
        {a.actionType}
        {a.target && (
          <span style={{ color: "var(--ink3)" }}>
            {" "}· {a.target}
            {a.namespace ? ` -n ${a.namespace}` : ""}
          </span>
        )}
      </div>
      <dl className="sx-why-grid">
        <dt>Reason</dt>
        <dd>
          <F f={a.reason} />
        </dd>
        <dt>Probability</dt>
        <dd>
          <F
            f={a.probability}
            show={(p) => (
              <>
                <span className="mono">{fmtNum(p.probability)}</span> calibrated, against a measured threshold of{" "}
                <span className="mono">{fmtNum(p.threshold)}</span>{" "}
                <span className={p.meets ? "okc" : "warnc"}>({p.meets ? "meets it" : "below it"})</span>
              </>
            )}
          />
        </dd>
        <dt>Reversibility</dt>
        <dd>
          <F f={a.reversibility} />
        </dd>
        <dt>Write binding</dt>
        <dd>
          <BindingView b={a.binding} />
        </dd>
        {a.command && (
          <>
            <dt>Command</dt>
            <dd className="mono">{a.command}</dd>
          </>
        )}
      </dl>
    </div>
  )
}

const PROBE_TONE: Record<string, string> = { RESOLVED: "ok", FAILED: "crit", UNKNOWN: "warn" }

function ApprovalCard({ approval }: { approval: ApprovalsWhy }) {
  const rows = isMissing(approval.rows) ? [] : approval.rows.value
  const head = rows.find((r) => r.link) ?? rows[0]
  return (
    <div className="sx-action" style={{ marginBottom: 10 }}>
      <div className="at">
        {head ? (
          <span className={`sx-badge ${head.status.tone}`}>{head.status.label}</span>
        ) : (
          <span className="sx-badge neutral">no approval</span>
        )}
        Approval
        {rows.length > 0 && (
          <span style={{ color: "var(--ink3)" }}>
            {" "}· {rows.length} request{rows.length === 1 ? "" : "s"}, newest first
          </span>
        )}
      </div>
      {isMissing(approval.rows) ? (
        <div className="sx-why-grid">
          <span className="na">{approval.rows.missing}</span>
        </div>
      ) : (
        <>
          <div className="sub" style={{ marginBottom: 6 }}>
            Each request binds one exact plan by the hash of its actions. Approving any other plan is refused.
          </div>
          {rows.map((r) => (
            <dl className="sx-why-grid" key={r.id} style={{ marginBottom: 6 }}>
              <dt>Status</dt>
              <dd>
                <span className={`sx-badge ${r.status.tone}`}>{r.status.label}</span>
                {r.link && <div className={r.link.tone === "ok" ? "sub" : "warnc"}>{r.link.text}</div>}
              </dd>
              <dt>Plan hash</dt>
              <dd className="mono" title={r.hash}>
                {r.hash.slice(0, 16)}…
              </dd>
              <dt>Approver</dt>
              <dd>
                <F f={r.approver} />
              </dd>
              <dt>Requested</dt>
              <dd className="mono">{r.requested}</dd>
              <dt>Expires</dt>
              <dd className="mono">{r.expires}</dd>
              <dt>Closed</dt>
              <dd>
                <F f={r.closed} />
              </dd>
            </dl>
          ))}
        </>
      )}
      {approval.orphan && <div className="warnc">{approval.orphan}</div>}
    </div>
  )
}

export function WhyPanel({
  clusterId,
  incidentId,
  source,
  metrics,
  metricsError,
  jobs,
  jobsError,
  approvals,
  approvalsError,
  approvalLink,
}: {
  clusterId: string
  incidentId: string
  source: Field<ReportSource>
  metrics: AgentMetrics | null
  metricsError: string | null
  jobs: JobLite[] | null
  jobsError: string | null
  approvals: ApprovalRecord[] | null
  approvalsError: string | null
  approvalLink: ApprovalLink | null
}) {
  const report = isMissing(source) ? null : source.value.report
  const plan = planWhy(report)
  const actions = isMissing(source) ? [] : actionWhys(source.value.report, source.value.metadata)
  const probe = probeWhy(report, isMissing(source) ? undefined : source.value.stage)
  const manifest = manifestWhy(jobs, jobsError, incidentId)
  const cost = costWhy(metrics, metricsError)
  const evidence = evidenceWhy(metrics, metricsError)
  const completeness = completenessWhy(metrics, metricsError)
  const approval = approvalsWhy(approvals, approvalsError, approvalLink)

  return (
    <section className="sx-why" aria-label="Why this happened">
      <div className="sx-phase" style={{ marginTop: 14 }}>
        <span className="lbl">Why this happened</span>
        <span className="tag">{isMissing(source) ? "no act report" : `from ${source.value.source}`}</span>
        <span className="rule" />
      </div>

      {isMissing(source) ? (
        <div className="sx-action na" style={{ marginBottom: 10 }}>
          {source.missing}
        </div>
      ) : (
        <>
          <dl className="sx-why-grid" style={{ marginBottom: 10 }}>
            <dt>Plan decision</dt>
            <dd>
              <F f={plan.aggregate} />
            </dd>
            <dt>Severity</dt>
            <dd>
              <F f={plan.severity} />
              {plan.rationale && <div className="sub">{plan.rationale}</div>}
              {plan.unknownTelemetry && (
                <div className="warnc">Some telemetry was missing, so severity was escalated rather than guessed.</div>
              )}
            </dd>
          </dl>
          {plan.noActions && (
            <div className="sx-action na" style={{ marginBottom: 10 }}>
              {plan.noActions}
            </div>
          )}
          {actions.map((a) => (
            <ActionCard key={a.index} a={a} />
          ))}
        </>
      )}

      <ApprovalCard approval={approval} />

      <div className="sx-action" style={{ marginBottom: 10 }}>
        <div className="at">
          {isMissing(probe) ? (
            <span className="sx-badge neutral">no probe</span>
          ) : (
            <span className={`sx-badge ${PROBE_TONE[probe.value.status] ?? "warn"}`}>
              {probe.value.status.toLowerCase()}
            </span>
          )}
          Recovery probe
          {!isMissing(probe) && <span style={{ color: "var(--ink3)" }}> · {probe.value.signal}</span>}
        </div>
        {isMissing(probe) ? (
          <div className="sx-why-grid">
            <span className="na">{probe.missing}</span>
          </div>
        ) : (
          <>
            <dl className="sx-why-grid">
              <dt>Before</dt>
              <dd className="mono">
                <F f={probe.value.before} />
              </dd>
              <dt>After</dt>
              <dd className="mono">
                <F f={probe.value.after} />
                {probe.value.improvement && ` · ${probe.value.improvement} improvement`}
              </dd>
              <dt>Threshold</dt>
              <dd className="mono">
                <F f={probe.value.threshold} />
              </dd>
              {probe.value.detail && (
                <>
                  <dt>Detail</dt>
                  <dd>{probe.value.detail}</dd>
                </>
              )}
            </dl>
            {probe.value.promql && (
              <details>
                <summary className="sx-tracesum">query</summary>
                <pre className="sx-logbox">{probe.value.promql}</pre>
              </details>
            )}
          </>
        )}
      </div>

      <div className="sx-action sx-why-strip">
        <div className="at">Run</div>
        <dl className="sx-why-grid">
          <dt>Manifest</dt>
          <dd>
            <F
              f={manifest}
              show={(m) => (
                <>
                  <span className="mono">{m.sha.slice(0, 16)}</span>{" "}
                  <Link href={`/clusters/${clusterId}/jobs?job=${m.jobId}`}>compare in Jobs →</Link>
                  {m.runs > 1 && <span className="sub"> latest of this incident&apos;s {m.runs} jobs</span>}
                  <div className={m.comparable ? "sub" : "warnc"}>
                    {m.comparable ? "comparable with other runs" : "not comparable"}
                    {m.nonComparableReasons.length > 0 && `: ${m.nonComparableReasons.join(" · ")}`}
                  </div>
                  {m.codeSha && (
                    <div className="sub mono">
                      code {m.codeSha.slice(0, 12)}
                      {m.dirty ? " (uncommitted changes)" : ""}
                    </div>
                  )}
                </>
              )}
            />
          </dd>
          <dt>Models</dt>
          <dd>
            {isMissing(manifest) ? (
              <span className="na">Unknown without a run manifest.</span>
            ) : (
              <F
                f={manifest.value.models}
                show={(routes) => (
                  <ul className="facts">
                    {routes.map((r) => (
                      <li key={r.model}>
                        {r.model}
                        {r.tasks.length > 0 && <span className="fk"> {r.tasks.join(", ")}</span>}
                      </li>
                    ))}
                  </ul>
                )}
              />
            )}
            {cost.fallbacks.length > 0 && (
              <div className="warnc">Fell back: {cost.fallbacks.join("; ")}</div>
            )}
          </dd>
          <dt>Figures from</dt>
          <dd>
            <F f={evidence.source} />
            {evidence.notes.map((n, i) => (
              <div key={i} className={n.tone === "warn" ? "warnc" : "sub"}>
                {n.text}
              </div>
            ))}
          </dd>
          <dt>Model calls</dt>
          <dd className="mono">
            <F f={cost.calls} />
          </dd>
          <dt>Cost (trace)</dt>
          <dd className="mono">
            <F f={cost.traceCost} />
          </dd>
          <dt>Spend ledger</dt>
          <dd className="mono">
            <F f={cost.ledger} />
            {!isMissing(cost.ledger) && (
              <div className="sub">
                Settled actual plus the worst case of calls not yet settled, over every run of this incident: an
                upper bound on what it cost.
              </div>
            )}
          </dd>
          <dt>Tokens</dt>
          <dd className="mono">
            <F f={cost.tokens} />
          </dd>
          <dt>Trace</dt>
          <dd>
            <F
              f={completeness.complete}
              show={(complete) => (
                <>
                  <span className={`sx-badge ${complete ? "ok" : "warn"}`}>{complete ? "complete" : "incomplete"}</span>
                  {completeness.spans !== undefined && (
                    <span className="mono">
                      {" "}
                      {completeness.spans} spans
                      {completeness.errorSpans ? `, ${completeness.errorSpans} errored` : ""}
                    </span>
                  )}
                  {completeness.rootTraceId && <div className="sub mono">root {completeness.rootTraceId}</div>}
                  {completeness.reasons.length > 0 && (
                    <ul className="facts">
                      {completeness.reasons.map((r, i) => (
                        <li key={`${i}:${r.code}`}>
                          {r.text} <span className="fk">{r.code}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
            />
          </dd>
        </dl>
      </div>
    </section>
  )
}
