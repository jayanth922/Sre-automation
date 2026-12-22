import type { ReactNode } from "react"

/**
 * The frame of every signed-out page. The panel shows the console's own time
 * bar and key, so the first thing a visitor learns is how to read it: which
 * part of an incident was the agent and which was a person.
 */
export function AuthShell({ title, intro, children }: { title?: string; intro?: ReactNode; children?: ReactNode }) {
  return (
    <div className="sx-auth">
      <div className="pitch">
        <div className="sx-wordmark">Sentinel</div>
        <div>
          <p>See what the agent did about each incident, who approved it, and whether it worked.</p>
          <div className="sx-span" aria-hidden>
            <i className="agent" style={{ flexGrow: 52 }} />
            <i className="person" style={{ flexGrow: 20 }} />
            <i className="agent" style={{ flexGrow: 8 }} />
            <i className="check" style={{ flexGrow: 20 }} />
          </div>
          <ul className="sx-spankey">
            <li className="agent">The agent works</li>
            <li className="person">A person decides</li>
            <li className="check">The fix is checked</li>
          </ul>
        </div>
      </div>
      <main className="pane">
        <div className="in">
          {title && <h1>{title}</h1>}
          {intro && <p>{intro}</p>}
          {children}
        </div>
      </main>
    </div>
  )
}

/** One labelled text field. */
export function AuthField({
  id,
  label,
  help,
  ...input
}: { id: string; label: string; help?: string } & React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <div>
      <label className="sx-label" htmlFor={id}>{label}</label>
      <input id={id} className="sx-input" aria-describedby={help ? `${id}-help` : undefined} {...input} />
      {help && <p className="sx-help" id={`${id}-help`}>{help}</p>}
    </div>
  )
}
