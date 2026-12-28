"use client"

import { useEffect, useState } from "react"
import Link from "next/link"
import { usePathname } from "next/navigation"
import { useAuth } from "@/lib/auth-context"
import { SignOut } from "@/components/console/SignOut"
import { cap, clusterSignal, clusterStatusTone, type Cluster } from "@/lib/console"

interface RailProps {
  cluster: Cluster
  /** The last status read failed, so what is shown may no longer be true. */
  unreachable?: boolean
  openIncidents: number
  awaitingApproval?: number
  approvalDegraded?: boolean
}

// Grouped by what someone comes here to do. The groups are not steps, so the
// entries carry no numbers.
const WATCH = [
  { label: "Overview", seg: "" },
  { label: "Incidents", seg: "incidents" },
  { label: "Services", seg: "services" },
  { label: "SLOs", seg: "slos" },
]
const ASK = [
  { label: "Ask the metrics", seg: "insights" },
  { label: "Trends and advice", seg: "analytics" },
]
const RECORD = [
  { label: "Agent runs", seg: "jobs" },
  { label: "Audit trail", seg: "audit" },
  { label: "Runbooks", seg: "runbooks" },
]
const MANAGE = [
  { label: "Team", seg: "team" },
  { label: "Settings", seg: "settings" },
]
const GROUPS = [
  { title: "Now", items: WATCH },
  { title: "Explore", items: ASK },
  { title: "What the agent did", items: RECORD },
  { title: "Manage", items: MANAGE },
]

export function Rail({ cluster, unreachable = false, openIncidents, awaitingApproval = 0, approvalDegraded = false }: RailProps) {
  const pathname = usePathname()
  const { user } = useAuth()
  const [open, setOpen] = useState(false)
  // Redraw each second so the signal's age counts up between reads.
  const [, tick] = useState(0)
  useEffect(() => {
    const t = setInterval(() => tick((n) => n + 1), 1000)
    return () => clearInterval(t)
  }, [])
  const waiting = awaitingApproval > 0 ? `${awaitingApproval} to approve` : openIncidents > 0 ? `${openIncidents} open` : ""
  const base = `/clusters/${cluster.id}`

  const isActive = (seg: string) => {
    if (seg === "") return pathname === base || pathname === `${base}/`
    return pathname === `${base}/${seg}` || pathname.startsWith(`${base}/${seg}/`)
  }

  const item = (it: { label: string; seg: string }) => (
    <Link
      key={it.seg || "overview"}
      href={it.seg ? `${base}/${it.seg}` : base}
      className={`sx-nav${isActive(it.seg) ? " on" : ""}`}
      aria-current={isActive(it.seg) ? "page" : undefined}
      onClick={() => setOpen(false)}
    >
      {it.label}
      {it.seg === "incidents" && (awaitingApproval > 0 || approvalDegraded) && (
        <span
          className="ct approve"
          title={
            approvalDegraded
              ? "Approval state could not be read for every open incident, so this count may be short"
              : `${awaitingApproval} awaiting your approval, ${openIncidents} open`
          }
        >
          {awaitingApproval > 0 ? awaitingApproval : ""}{approvalDegraded ? "?" : ""} to approve
        </span>
      )}
      {/* Both do not fit the rail; an incident waiting for approval is an open one. */}
      {it.seg === "incidents" && openIncidents > 0 && awaitingApproval === 0 && !approvalDegraded && <span className="ct">{openIncidents} open</span>}
    </Link>
  )

  return (
    <aside className={`sx-rail sx-scroll${open ? " open" : ""}`}>
      <div className="sx-mast">
        <div className="sx-wordmark">Sentinel</div>
        <button type="button" className="sx-btn small sx-menu" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "Close menu" : waiting ? `Menu, ${waiting}` : "Menu"}
        </button>
      </div>

      <Link
        href="/?pick=1"
        className="sx-env"
        title="Sentinel asks this cluster's Prometheus every 15 seconds. It reads as offline after 15 minutes without an answer or an alert."
      >
        <b>{cluster.name}</b>
        <span className="sig">
          <i style={{ background: unreachable ? "var(--warn)" : clusterStatusTone(cluster.status) }} />
          {unreachable ? "Status unknown, Sentinel's API is not answering" : clusterSignal(cluster)}
        </span>
        <span className="sw">Switch cluster</span>
      </Link>

      {GROUPS.map((g) => (
        <nav key={g.title} aria-label={g.title}>
          <div className="sx-navsec">{g.title}</div>
          {g.items.map(item)}
        </nav>
      ))}

      <div className="sp" />

      <div className="sx-who">
        <Link href={`${base}/team#account`} title="Your account: change your password">
          {user?.email ?? "—"}
        </Link>
        <div className="sx-row" style={{ justifyContent: "space-between", marginTop: 6 }}>
          <span style={{ color: "var(--ink3)" }}>{cap(user?.role ?? "member")}</span>
          <SignOut className="sx-btn small">Sign out</SignOut>
        </div>
      </div>
    </aside>
  )
}
