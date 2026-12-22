"use client"

import { type ReactNode, useState } from "react"
import Link from "next/link"
import { api } from "@/lib/auth-context"
import { apiErrorDetail } from "@/lib/console"
import {
  type ActionWhy,
  type AgentMetrics,
  type ApprovalLink,
  type ApprovalRecord,
  type ApprovalsWhy,
  type Binding,
  type BoundedText,
  type EvidenceArtifact,
  type EvidenceDetail,
  type EvidenceRow,
  type Field,
  type JobLite,
  type LearningRow,
  type Reflection,
  type ReportSource,
  type SeverityReading,
  type SpecialistEvidence,
  type TimelineEventLite,
  actionWhys,
  approvalsWhy,
  completenessWhy,
  costWhy,
  evidenceWhy,
  fmtNum,
  hypothesesWhy,
  isMissing,
  learningWhy,
  manifestWhy,
  planWhy,
  probeWhy,
  severityEvidenceWhy,
  specialistEvidenceWhy,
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
    <div className="sx-action">
      <div className="at">
        {isMissing(a.decision) ? (
          <span className="sx-badge neutral">no decision</span>
        ) : (
          <span className={`sx-badge ${a.decision.value.tone}`}>{a.decision.value.label}</span>
        )}
        <span>{a.actionType.replace(/_/g, " ")}</span>
        {a.target && (
          <span style={{ color: "var(--ink3)" }}>
            {a.target}
            {a.namespace ? ` in ${a.namespace}` : ""}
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
    <div className="sx-action">
      <div className="at">
        {head ? (
          <span className={`sx-badge ${head.status.tone}`}>{head.status.label}</span>
        ) : (
          <span className="sx-badge neutral">no approval</span>
        )}
        Approval
        {rows.length > 0 && (
          <span style={{ color: "var(--ink3)" }}>
            {rows.length} request{rows.length === 1 ? "" : "s"}, newest first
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

/** A card whose whole body is the reason there is nothing to show. */
function MissingBody({ why }: { why: string }) {
  return (
    <div className="sx-why-grid">
      <span className="na">{why}</span>
    </div>
  )
}

function SeverityReadings({ f }: { f: Field<SeverityReading[]> }) {
  if (isMissing(f)) return <span className="na">{f.missing}</span>
  const read = f.value.filter((r) => !isMissing(r.value))
  const unread = f.value.filter((r) => isMissing(r.value))
  return (
    <>
      {read.length} reading{read.length === 1 ? "" : "s"}
      {unread.length > 0 && `, with ${unread.length} more unavailable`}
      <details>
        <summary className="sx-tracesum">Show each reading and its source</summary>
        <ul className="facts">
          {f.value.map((r, i) => (
            <li key={`${i}:${r.field}`}>
              <span className="fk">{r.field}:</span> <F f={r.value} />{" "}
              <span className="fk">
                from {r.source}
                {!isMissing(r.value) && `, ${r.observed}`}
              </span>
            </li>
          ))}
        </ul>
      </details>
    </>
  )
}

function ReflectionView({ r }: { r: Reflection }) {
  return (
    <div style={{ marginBottom: 8 }}>
      <div className="sub">
        {r.label}, {r.at}
      </div>
      {isMissing(r.ranking) ? (
        <MissingBody why={r.ranking.missing} />
      ) : (
        <dl className="sx-why-grid">
          {r.ranking.value.map((h) => (
            <div key={h.rank} style={{ display: "contents" }}>
              <dt>{h.rank === 1 ? "Most likely" : `Ranked ${h.rank}`}</dt>
              <dd>
                {h.hypothesis}
                <div className="sub">
                  confidence <F f={h.confidence} />
                  {h.service && `, service ${h.service}`}
                  {h.faultMode && `, fault ${h.faultMode}`}
                </div>
                <div className="sub">
                  {h.rank === 1 ? "Why: " : "Why lower: "}
                  <F f={h.why} />
                </div>
              </dd>
            </div>
          ))}
          {r.evidence.length > 0 && (
            <>
              <dt>Cites</dt>
              <dd>
                <ul className="facts">
                  {r.evidence.map((e, i) => (
                    <li key={i}>
                      {e.claim} <span className="fk">{e.source}</span>
                    </li>
                  ))}
                </ul>
              </dd>
            </>
          )}
          {r.unknowns.length > 0 && (
            <>
              <dt>Unknown</dt>
              <dd>
                <ul className="facts">
                  {r.unknowns.map((u) => (
                    <li key={u.text}>
                      {u.text}
                      {u.decisive && <span className="warnc"> (could change the answer)</span>}
                    </li>
                  ))}
                </ul>
              </dd>
            </>
          )}
        </dl>
      )}
      {r.notes.map((n) => (
        <div key={n.text} className={n.tone === "warn" ? "warnc" : "sub"}>
          {n.text}
        </div>
      ))}
    </div>
  )
}

function HypothesesCard({ f }: { f: Field<Reflection[]> }) {
  return (
    <div className="sx-action">
      <div className="at">What it thought was wrong</div>
      {isMissing(f) ? (
        <MissingBody why={f.missing} />
      ) : (
        <>
          <div className="sub" style={{ marginBottom: 6 }}>
            In the order the model ranked them. The confidences are its own and are not calibrated.
          </div>
          {f.value.map((r) => (
            <ReflectionView key={r.key} r={r} />
          ))}
        </>
      )}
    </div>
  )
}

function LearningCard({ f }: { f: Field<LearningRow[]> }) {
  return (
    <div className="sx-action">
      
      {isMissing(f) ? (
        <MissingBody why={f.missing} />
      ) : (
        <dl className="sx-why-grid">
          {f.value.map((row) => (
            <div key={row.name} style={{ display: "contents" }}>
              <dt>{row.name}</dt>
              <dd>
                <F
                  f={row.outcome}
                  show={(o) => (
                    <>
                      <span className={`sx-badge ${o.tone}`}>{o.label}</span> {o.reason}
                      {o.reference && (
                        <div className="sub mono">
                          {o.href ? (
                            <a href={o.href} target="_blank" rel="noreferrer">
                              {o.reference}
                            </a>
                          ) : (
                            o.reference
                          )}
                        </div>
                      )}
                    </>
                  )}
                />
              </dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  )
}

function Bounded({ t }: { t: BoundedText }) {
  return (
    <>
      {t.text ? <pre className="sx-logbox">{t.text}</pre> : <span className="na">empty</span>}
      {t.omitted_chars > 0 && (
        <div className="warnc">{t.omitted_chars.toLocaleString("en-US")} more characters are stored but not shown.</div>
      )}
    </>
  )
}

function TranscriptView({ d }: { d: EvidenceDetail }) {
  return (
    <div>
      <div className="sub">The content matched its stored digest on this read. Credentials are removed before display.</div>
      {d.omitted_messages > 0 && (
        <div className="warnc">
          {d.omitted_messages} of {d.message_count} messages are stored but not shown.
        </div>
      )}
      {d.messages.length === 0 && <div className="na">The specialist recorded no messages.</div>}
      {d.messages.map((m, i) => (
        <div key={i} style={{ marginTop: 8 }}>
          <span className="sub mono">
            {i + 1}. {m.type}
            {m.tool_name && ` ${m.tool_name}`}
            {m.tool_status && ` (${m.tool_status})`}
          </span>
          {(m.content.text || m.tool_calls.length === 0) && <Bounded t={m.content} />}
          {m.tool_calls.map((c, j) => (
            <div key={j}>
              <span className="sub mono">calls {c.name}</span>
              <Bounded t={c.arguments} />
            </div>
          ))}
        </div>
      ))}
      <div style={{ marginTop: 8 }}>
        <span className="sub mono">final report</span>
        <Bounded t={d.raw_response} />
      </div>
      {d.tool_failures.length > 0 && (
        <ul className="facts">
          {d.tool_failures.map((f, i) => (
            <li key={i} className="warnc">
              {Object.entries(f)
                .map(([k, v]) => `${k}: ${v}`)
                .join(", ")}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

/** One stored transcript, read only when opened: it can be large. */
function EvidenceItem({ incidentId, row }: { incidentId: string; row: EvidenceRow }) {
  const [detail, setDetail] = useState<EvidenceDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = async () => {
    setBusy(true)
    setError(null)
    try {
      const { data } = await api.get<EvidenceDetail>(`/incidents/${incidentId}/evidence/${row.id}`)
      setDetail(data)
    } catch (e) {
      setError(apiErrorDetail(e, "the request failed"))
    } finally {
      setBusy(false)
    }
  }

  return (
    <details
      onToggle={(e) => {
        if (e.currentTarget.open && !detail && !busy) load()
      }}
    >
      <summary className="sx-tracesum">
        {row.agent}
        {row.notes.length > 0 && <span className="warnc"> ({row.notes.join(", ")})</span>}
      </summary>
      <div className="sub">
        {row.size}, stored {row.stored}, <span title={row.sha}>sha256 <span className="mono">{row.sha.slice(0, 12)}</span></span>
      </div>
      {busy && <div className="na">Loading the transcript.</div>}
      {error && <div className="warnc">{error}</div>}
      {detail && <TranscriptView d={detail} />}
    </details>
  )
}

function SpecialistEvidenceCard({ incidentId, ev }: { incidentId: string; ev: SpecialistEvidence }) {
  return (
    <div className="sx-action">
      
      {isMissing(ev.rows) ? (
        <MissingBody why={ev.rows.missing} />
      ) : (
        <>
          <div className="sub">What each specialist asked its tools and what came back. Open one to read the whole exchange.</div>
          {ev.rows.value.map((row) => (
            <EvidenceItem key={row.id} incidentId={incidentId} row={row} />
          ))}
        </>
      )}
      {ev.unbacked.map((n, i) => (
        <div key={i} className="warnc">
          {n}
        </div>
      ))}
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
  events,
  artifacts,
  artifactsError,
  children,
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
  events: readonly TimelineEventLite[]
  artifacts: EvidenceArtifact[] | null
  artifactsError: string | null
  /** The investigation, shown between the evidence and the run record. */
  children?: ReactNode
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
  const graphMetadata = isMissing(source) ? null : source.value.metadata
  const specialists = specialistEvidenceWhy(artifacts, artifactsError, events, graphMetadata)

  return (
    <div className="sx-why">
      <div id="why" className="sx-secttl">
        <h2>Why it chose this</h2>
        <span className="meta">{isMissing(source) ? "No plan was recorded" : `From ${source.value.source}`}</span>
      </div>
      <HypothesesCard f={hypothesesWhy(events)} />

      {isMissing(source) ? (
        <div className="sx-action na">
          {source.missing}
        </div>
      ) : (
        <>
          <div className="sx-action">
          <div className="at">What it was allowed to do</div>
          <dl className="sx-why-grid">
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
            <dt>Measured from</dt>
            <dd>
              <SeverityReadings f={severityEvidenceWhy(report)} />
            </dd>
          </dl>
          </div>
          {plan.noActions && (
            <div className="sx-action na">
              {plan.noActions}
            </div>
          )}
          {actions.map((a) => (
            <ActionCard key={a.index} a={a} />
          ))}
        </>
      )}

      <ApprovalCard approval={approval} />

      <div className="sx-action">
        <div className="at">
          {isMissing(probe) ? (
            <span className="sx-badge neutral">not run</span>
          ) : (
            <span className={`sx-badge ${PROBE_TONE[probe.value.status] ?? "warn"}`}>
              {probe.value.status.toLowerCase()}
            </span>
          )}
          Recovery check
          {!isMissing(probe) && <span style={{ color: "var(--ink3)" }}>{probe.value.signal}</span>}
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
                {probe.value.improvement && `, ${probe.value.improvement} better`}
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
                <summary className="sx-tracesum">Show the query</summary>
                <pre className="sx-logbox">{probe.value.promql}</pre>
              </details>
            )}
          </>
        )}
      </div>

      <div id="evidence" className="sx-secttl"><h2>Evidence it read</h2></div>
      <SpecialistEvidenceCard incidentId={incidentId} ev={specialists} />

      {children}

      <details id="learned" className="sx-fold">
        <summary>What it learned</summary>
        <LearningCard f={learningWhy(source)} />
      </details>

      <details id="run" className="sx-fold" style={{ marginTop: 0 }}>
        <summary>Run record <span className="meta">models, cost and trace</span></summary>
        <dl className="sx-why-grid">
          <dt>Manifest</dt>
          <dd>
            <F
              f={manifest}
              show={(m) => (
                <>
                  <span className="mono">{m.sha.slice(0, 16)}</span>{" "}
                  <Link href={`/clusters/${clusterId}/jobs?job=${m.jobId}`}>Compare this run with another</Link>
                  {m.runs > 1 && <span className="sub"> latest of this incident&apos;s {m.runs} jobs</span>}
                  <div className={m.comparable ? "sub" : "warnc"}>
                    {m.comparable ? "comparable with other runs" : "not comparable"}
                    {m.nonComparableReasons.length > 0 && `: ${m.nonComparableReasons.join(", ")}`}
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
      </details>
    </div>
  )
}
