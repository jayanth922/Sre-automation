"use client"

import { useCallback, useRef, useState } from "react"
import Link from "next/link"
import { api } from "@/lib/auth-context"
import { apiErrorDetail, fmtTimeUTC } from "@/lib/console"
import { type AuditLike, type Check, type CheckState, auditCheck, checksFrom } from "@/lib/evidence"
import { sentences } from "@/lib/plain"
import type { BoundedText, EvidenceDetail, EvidenceRow } from "@/lib/why"
import { InlineMarkdown, Markdown } from "@/components/console/Markdown"
import { Points } from "@/components/console/Report"

const STATE: Record<CheckState, { label: string; tone: string }> = {
  ok: { label: "answered", tone: "ok" },
  empty: { label: "nothing found", tone: "neutral" },
  refused: { label: "not allowed", tone: "warn" },
  failed: { label: "failed", tone: "crit" },
  unknown: { label: "answer not matched", tone: "neutral" },
}

const SOURCE: Record<string, string> = { kubernetes: "Kubernetes", metrics: "Metrics", logs: "Logs", github: "GitHub", runbooks: "Runbooks" }

const omittedNote = (n: number) => `${n.toLocaleString("en-US")} more characters are stored but not shown.`

/** What was asked, what came back, and the exact query behind a click. */
function CheckView({ c, who }: { c: Check; who?: string }) {
  const s = STATE[c.state]
  return (
    <li className="sx-ask">
      <div className="q">
        <span><InlineMarkdown text={c.asked} /></span>
        {c.state !== "ok" && <span className={`sx-badge ${s.tone}`}>{c.state === "unknown" && c.raw ? "see the answer" : s.label}</span>}
      </div>
      {who && <div className="who">{who}</div>}
      {c.answer.length > 0 && (
        <ul>{c.answer.map((a, i) => <li key={i}><InlineMarkdown text={a} /></li>)}</ul>
      )}
      {(c.query || c.raw) && (
        <details>
          <summary className="sx-tracesum">Show the exact query and answer</summary>
          <div className="lbl">Asked with <code>{c.tool}</code></div>
          <pre className="sx-logbox">{c.query || "No arguments."}</pre>
          {c.raw && (
            <>
              <div className="lbl">Came back</div>
              <pre className="sx-logbox tall">{c.raw}</pre>
            </>
          )}
          {c.omitted > 0 && <div className="sub">{omittedNote(c.omitted)}</div>}
        </details>
      )}
    </li>
  )
}

function Bounded({ t }: { t: BoundedText }) {
  return (
    <>
      {t.text ? <pre className="sx-logbox tall">{t.text}</pre> : <span className="na">empty</span>}
      {t.omitted_chars > 0 && <div className="sub">{omittedNote(t.omitted_chars)}</div>}
    </>
  )
}

/** The exchange exactly as stored, for checking the plain version against. */
function RawExchange({ d }: { d: EvidenceDetail }) {
  return (
    <details>
      <summary className="sx-tracesum">Show the raw exchange, {d.message_count} message{d.message_count === 1 ? "" : "s"}</summary>
      <div className="sub">It matched its stored fingerprint when it was read just now. Credentials are removed before display.</div>
      {d.omitted_messages > 0 && <div className="warnc">{d.omitted_messages} of {d.message_count} messages are stored but not shown.</div>}
      {d.messages.map((m, i) => (
        <div key={i} style={{ marginTop: 10 }}>
          <div className="lbl">{i + 1}. {m.tool_name ? `Answer from ${m.tool_name}` : m.type === "human" ? "Instruction" : "Agent"}{m.tool_status === "error" && ", not run or failed"}</div>
          {(m.content.text || m.tool_calls.length === 0) && <Bounded t={m.content} />}
          {m.tool_calls.map((c, j) => (
            <div key={j}>
              <div className="lbl">Asks {c.name}</div>
              <Bounded t={c.arguments} />
            </div>
          ))}
        </div>
      ))}
    </details>
  )
}

function Exchange({ d, finding, log }: { d: EvidenceDetail; finding: string; log: AuditLike[] }) {
  const checks = checksFrom(d, log)
  const refused = checks.filter((c) => c.state === "refused").length
  const failed = checks.filter((c) => c.state === "failed").length
  return (
    <div className="sx-exchange">
      {finding && (
        <section>
          <h4>What it found</h4>
          <Points points={sentences(finding.replace(/\s*\n\s*/g, " "))} />
        </section>
      )}
      <section>
        <h4>What it checked</h4>
        {checks.length === 0 ? (
          <p className="na">It called no tool of its own. Its report is based on what it was given at the start.</p>
        ) : (
          <>
            {refused > 0 && (
              <p>
                {refused === 1 ? "One question was" : `${refused} questions were`} turned down before reaching the source,
                because of how {refused === 1 ? "it was" : "they were"} asked. The source itself was working.
              </p>
            )}
            {failed > 0 && <p className="warnc">{failed === 1 ? "One call" : `${failed} calls`} failed, so that evidence is missing.</p>}
            <ul className="sx-asks">{checks.map((c) => <CheckView key={c.key} c={c} />)}</ul>
          </>
        )}
      </section>
      {d.raw_response.text && (
        <details>
          <summary className="sx-tracesum">Read its full report</summary>
          <div style={{ marginTop: 10 }}><Markdown text={d.raw_response.text} /></div>
          {d.raw_response.omitted_chars > 0 && <div className="sub">{omittedNote(d.raw_response.omitted_chars)}</div>}
        </details>
      )}
      <RawExchange d={d} />
    </div>
  )
}

/** One stored exchange, read only when opened: it can be large. */
function EvidenceItem({ incidentId, row, callLog }: { incidentId: string; row: EvidenceRow; callLog: () => Promise<AuditLike[]> }) {
  const [read, setRead] = useState<{ d: EvidenceDetail; log: AuditLike[] } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const load = async () => {
    setBusy(true)
    setError(null)
    try {
      const { data: d } = await api.get<EvidenceDetail>(`/incidents/${incidentId}/evidence/${row.id}`)
      // Older records do not say which answer belongs to which call. The call
      // log does, so it is read only for those.
      const untied = d.messages.some((m) => m.tool_name && !m.tool_call_id)
      setRead({ d, log: untied ? await callLog() : [] })
    } catch (e) {
      setError(apiErrorDetail(e, "the request failed"))
    } finally {
      setBusy(false)
    }
  }

  return (
    <details className="sx-spec" onToggle={(e) => { if (e.currentTarget.open && !read && !busy) load() }}>
      <summary>
        {SOURCE[row.agent] ?? row.agent}
        {row.notes.length > 0 && <span className="meta">{row.notes.join(", ")}</span>}
      </summary>
      {busy && <div className="na">Loading what it read.</div>}
      {error && <div className="warnc">Couldn’t load this evidence: {error}</div>}
      {read && <Exchange d={read.d} finding={row.finding} log={read.log} />}
      <div className="sub" title={row.sha}>{row.size}, stored {row.stored}, fingerprint <span className="mono">{row.sha.slice(0, 12)}</span></div>
    </details>
  )
}

export function EvidenceList({ incidentId, rows }: { incidentId: string; rows: EvidenceRow[] }) {
  const log = useRef<Promise<AuditLike[]> | null>(null)
  // Without the log an answer is shown as not matched, which is still true.
  const callLog = useCallback(() =>
    (log.current ??= api.get<AuditLike[]>(`/incidents/${incidentId}/logs`).then((r) => r.data, () => [])), [incidentId])
  return <>{rows.map((row) => <EvidenceItem key={row.id} incidentId={incidentId} row={row} callLog={callLog} />)}</>
}

export interface AuditRow extends AuditLike {
  timestamp?: string | null
  agent_name?: string | null
}

/** The call log in the order the calls ran. */
export function CallLog({ rows }: { rows: AuditRow[] }) {
  return (
    <ul className="sx-asks">
      {[...rows].reverse().map((row) => {
        const who = `${row.agent_name || "Agent"}${row.timestamp ? ` at ${fmtTimeUTC(row.timestamp)} UTC` : ""}`
        const c = auditCheck(row)
        if (c) return <CheckView key={row.id} c={c} who={who} />
        const line = row.error_message || row.tool_args || row.result
        return (
          <li className="sx-ask" key={row.id}>
            <div className="q">{row.tool_name || "Note"}</div>
            <div className="who">{who}</div>
            {line && <Points points={sentences(line)} />}
          </li>
        )
      })}
    </ul>
  )
}

export interface LangfuseRun {
  state: "not_connected" | "error" | "empty" | "ready"
  detail: string
  project_name?: string | null
  session_url?: string | null
  traces: { id: string; name: string; url: string; started_at?: string | null; observations: number; model_calls: number; tool_calls: number; errors: number; tokens: number; cost_usd: number | null }[]
  models: { name: string; calls: number; tokens: number; cost_usd: number | null }[]
  partial: boolean
}

const n = (v: number) => v.toLocaleString("en-US")
const usd = (v: number | null) => (v === null ? "not priced" : `$${v.toFixed(v < 1 ? 3 : 2)}`)

/** The run as Langfuse recorded it, with the way in to the whole of it. */
export function LangfuseView({ run, error, clusterId }: { run: LangfuseRun | null; error: string | null; clusterId: string }) {
  if (error) return <p className="na">{error}</p>
  if (!run) return <p className="na">Asking Langfuse for this run.</p>
  if (run.state === "not_connected") {
    return (
      <p>
        Langfuse is not connected, so there is no full recording to open.{" "}
        <Link href={`/clusters/${clusterId}/team`}>Connect it on the Team page</Link>. Runs from then on are recorded; earlier ones cannot be.
      </p>
    )
  }
  const link = run.session_url && <a className="sx-open" href={run.session_url} target="_blank" rel="noreferrer">Open the full run in Langfuse</a>
  if (run.state !== "ready") return <><p className={run.state === "error" ? "warnc" : "na"}>{run.detail}</p>{link}</>
  const sum = (k: "model_calls" | "tool_calls" | "errors" | "tokens") => run.traces.reduce((t, x) => t + x[k], 0)
  const costs = run.traces.map((t) => t.cost_usd).filter((c): c is number => c !== null)
  return (
    <>
      {link}
      <dl className="sx-why-grid">
        <dt>Model calls</dt><dd>{n(sum("model_calls"))}</dd>
        <dt>Tool calls</dt><dd>{n(sum("tool_calls"))}</dd>
        <dt>Errors</dt><dd className={sum("errors") ? "warnc" : undefined}>{sum("errors") ? n(sum("errors")) : "None"}</dd>
        <dt>Tokens</dt><dd>{n(sum("tokens"))}</dd>
        <dt>Cost</dt><dd>{usd(costs.length ? costs.reduce((a, b) => a + b, 0) : null)}</dd>
        {run.models.length > 0 && (
          <>
            <dt>By model</dt>
            <dd><ul className="facts">{run.models.map((m) => <li key={m.name}>{m.name} <span className="fk">{n(m.calls)} calls, {n(m.tokens)} tokens, {usd(m.cost_usd)}</span></li>)}</ul></dd>
          </>
        )}
        {run.traces.length > 1 && (
          <>
            <dt>Parts</dt>
            <dd><ul className="facts">{run.traces.map((t) => <li key={t.id}><a href={t.url} target="_blank" rel="noreferrer">{t.name}</a> <span className="fk">{n(t.model_calls)} model calls, {n(t.tool_calls)} tool calls</span></li>)}</ul></dd>
          </>
        )}
      </dl>
      {run.partial && <p className="warnc">This run is longer than what was read here, so the figures are a minimum. Langfuse has all of it.</p>}
    </>
  )
}
