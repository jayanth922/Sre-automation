import { Points } from "@/components/console/Report"
import type { FixPhase } from "@/lib/account"
import { ranActions } from "@/lib/actions"
import type { ActReport } from "@/lib/why"

const upper = (t: string) => t.charAt(0).toUpperCase() + t.slice(1)

/** The actions the agent took, in order, ending with whether they worked. */
export function Ran({ report, approved, phase, closed = false }: { report: ActReport | null; approved?: string; phase: FixPhase; closed?: boolean }) {
  const { ran, actions } = ranActions(report, approved, phase)
  if (actions.length === 0 && (!phase || phase === "stopped")) return null
  const check = ran ? report?.verification : undefined
  const halted = report?.remediation_halted?.reason || report?.live_error
  const worked = check?.status === "RESOLVED"
  const heading = ran ? "What it ran" : phase === "running" ? "Running now" : phase === "waiting" || phase === "expired" ? "Proposed fix" : phase === "unreported" ? "Approved fix" : "What it planned"
  return (
    <section className="sx-remedy sx-ran" aria-label={heading}>
      <div className="h">{heading}</div>
      {actions.length === 0 && <div className="sx-action"><div className="at">{phase === "running" ? "Sentinel is running the approved fix" : phase === "unreported" ? "A fix was approved" : phase === "expired" ? "Sentinel had a fix ready" : "Sentinel has a fix ready"}</div></div>}
      {actions.map((a, i) => (
        <div className="sx-action" key={i}>
          <div className="top">
            <span className="at">{a.title}</span>
            <span className={`sx-badge ${a.state.tone}`}>{a.state.label}</span>
          </div>
          {a.points.length > 0 && <Points points={a.points} />}
          {a.link && <a className="sx-link" href={a.link} target="_blank" rel="noreferrer">Open the pull request</a>}
          {a.permission && <div className="ad">{a.permission}</div>}
          {a.asks.length > 0 && (
            <details>
              <summary className="sx-tracesum">What it asked a person to do</summary>
              <ol className="asks">{a.asks.map((t, j) => <li key={j}>{t}</li>)}</ol>
            </details>
          )}
          {a.why.length > 0 && (
            <details>
              <summary className="sx-tracesum">The agent’s reason</summary>
              <ul className="asks">{a.why.map((t, j) => <li key={j}>{t}</li>)}</ul>
            </details>
          )}
          {(a.command || a.raw) && (
            <details>
              <summary className="sx-tracesum">{a.raw ? "Command and full result" : "Command"}</summary>
              {a.command && <div className="sx-logbox">{a.command}</div>}
              {a.raw && <div className="sx-logbox tall">{a.raw}</div>}
            </details>
          )}
        </div>
      ))}
      {check && (
        <div className="sx-action">
          <div className="top">
            <span className="at">Checked whether it worked</span>
            <span className={`sx-badge ${worked ? "ok" : check.status === "FAILED" ? "crit" : "warn"}`}>
              {worked ? "Recovered" : check.status === "FAILED" ? "Not fixed" : "Not confirmed"}
            </span>
          </div>
          {check.detail && <div className="ad">{upper(check.detail)}.</div>}
        </div>
      )}
      {halted && <div className="sx-dry">Stopped early: {halted}</div>}
      {!ran && phase === "running" && <div className="sx-dry">The result of each step, and whether the service recovered, will show here when the fix finishes.</div>}
      {!ran && phase === "unreported" && <div className="sx-dry">The incident was closed before Sentinel recorded what the fix did. If the fix is still finishing, its result will show here.</div>}
      {!ran && phase === "expired" && <div className="sx-dry">Nobody approved this in time, so nothing ran.{!closed && " Sentinel cannot ask again on this incident. If the problem is still there, resolve the incident in its Slack thread, and the next alert starts a new investigation."}</div>}
      {phase === "waiting" && <div className="sx-dry">{`Nothing has run yet. Reply "approve fix" in the incident's Slack thread to run it.`}</div>}
    </section>
  )
}
