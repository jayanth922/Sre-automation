"use client"

import { useEffect, useState, type ReactNode } from "react"
import { pageNumbers, pageOf } from "@/lib/paging"

/**
 * Live "updated Ns ago" label that ticks every second, so the header always
 * shows how fresh the data is. Pass the ms timestamp of the last successful load.
 */
export function useFreshness(updatedAtMs: number): string {
  const [now, setNow] = useState(0)
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(t)
  }, [])
  const secs = Math.max(0, Math.floor(((now || updatedAtMs) - updatedAtMs) / 1000))
  if (secs < 2) return "updated just now"
  if (secs < 60) return `updated ${secs}s ago`
  const m = Math.floor(secs / 60)
  return `updated ${m}m ago`
}

export function SectionTitle({ title, meta, action }: { title: string; meta?: ReactNode; action?: ReactNode; }) {
  return (
    <div className="sx-secttl">
      <h2>{title}</h2>
      {meta !== undefined && <span className="meta">{meta}</span>}
      <div className="rule" />
      {action}
    </div>
  )
}

export function Spinner() {
  return <div className="sx-spinner" role="status" aria-label="Loading" />
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="sx-empty">{children}</div>
}

export function ErrorNote({ children }: { children: ReactNode }) {
  return (
    <div className="sx-empty err" role="alert">
      {children}
    </div>
  )
}

/** Ten rows of a list at a time. `key` names what is being listed: when it
 *  changes, as with a new filter, the list starts again at its first page. */
export function usePaged<T>(all: T[], key = "") {
  const [at, setAt] = useState({ key, page: 1 })
  const view = pageOf(all, at.key === key ? at.page : 1)
  return { ...view, go: (page: number) => setAt({ key, page }) }
}

/** Nothing to show for a list that fits on one page. */
export function Pager({ page, pages, first, last, total, go, what }: {
  page: number; pages: number; first: number; last: number; total: number; go: (page: number) => void; what: string
}) {
  if (pages < 2) return null
  return (
    <nav className="sx-pager" aria-label={`Pages of ${what}`}>
      <span>{first} to {last} of {total} {what}</span>
      <div>
        <button type="button" onClick={() => go(page - 1)} disabled={page === 1}>Previous</button>
        {pageNumbers(page, pages).map((n, i) =>
          n === 0 ? <i key={`gap${i}`} aria-hidden="true">…</i> : (
            <button key={n} type="button" className={n === page ? "on" : ""} aria-label={`Page ${n}`} aria-current={n === page ? "page" : undefined} onClick={() => go(n)}>{n}</button>
          ))}
        <button type="button" onClick={() => go(page + 1)} disabled={page === pages}>Next</button>
      </div>
    </nav>
  )
}
