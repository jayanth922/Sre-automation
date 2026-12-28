// What a cluster's incidents have in common: how they ended, and what the agent
// did each time an alert came back. Counted from the recorded outcomes only.

import type { Incident } from "./console.ts"
import { askedForPerson, changesMade } from "./account.ts"

export type Ending = "fixed" | "unconfirmed" | "proposed" | "person" | "unchanged" | "open"

export const ENDINGS: Record<Ending, string> = {
  fixed: "The agent fixed it and recovery was confirmed",
  unconfirmed: "The agent made a change, but recovery was not confirmed",
  proposed: "The agent opened a pull request with a tested code fix",
  person: "The agent asked a person to step in",
  unchanged: "It cleared with no change by the agent on record",
  open: "Still open",
}

type Row = Pick<Incident, "id" | "title" | "status" | "outcome" | "created_at">

export function ending(inc: Pick<Row, "status" | "outcome">): Ending {
  if (inc.status !== "resolved") return "open"
  const outcome = inc.outcome ?? null
  if (changesMade(outcome).length) return outcome?.verification?.status?.toUpperCase() === "RESOLVED" ? "fixed" : "unconfirmed"
  if (outcome?.pull_request) return "proposed"
  return askedForPerson(outcome) ? "person" : "unchanged"
}

/** Null when this server does not send outcomes, so nothing is guessed. */
export function endings(rows: Row[]): { ending: Ending; count: number }[] | null {
  if (rows.some((r) => r.outcome === undefined)) return null
  const all = rows.map(ending)
  return (Object.keys(ENDINGS) as Ending[])
    .map((e) => ({ ending: e, count: all.filter((x) => x === e).length }))
    .filter((e) => e.count > 0)
}

const FIX: Record<string, string> = {
  rollback: "Rolled back",
  restart: "Restarted",
  scale: "Scaled",
  recreate_pod: "Replaced a pod",
  patch: "Changed settings",
  config_change: "Changed settings",
  revert_commit: "Proposed a code revert",
  revert_pr: "Proposed a code revert",
}

export interface Repeat {
  title: string
  count: number
  /** The newest one, to open. */
  latest: { id: string; at: string }
  /** Each fix the agent used, and how often recovery was confirmed after it. */
  fixes: { what: string; times: number; held: number }[]
}

/** Alerts that opened more than one incident, most frequent first. */
export function repeats(rows: Row[]): Repeat[] {
  const groups = new Map<string, Row[]>()
  for (const r of rows) groups.set(r.title, [...(groups.get(r.title) ?? []), r])
  return [...groups.entries()]
    .filter(([, g]) => g.length > 1)
    .map(([title, g]) => {
      const fixes = new Map<string, { what: string; times: number; held: number }>()
      for (const r of g) {
        const did = [...new Set(changesMade(r.outcome ?? null).map((a) => FIX[a.action_type ?? ""] ?? "Made a change"))]
        if (!did.length) continue
        const what = did.map((d, i) => (i ? d.charAt(0).toLowerCase() + d.slice(1) : d)).join(" and ")
        const f = fixes.get(what) ?? { what, times: 0, held: 0 }
        f.times += 1
        if (ending(r) === "fixed") f.held += 1
        fixes.set(what, f)
      }
      const last = g.reduce((a, b) => (Date.parse(b.created_at) > Date.parse(a.created_at) ? b : a))
      return { title, count: g.length, latest: { id: last.id, at: last.created_at }, fixes: [...fixes.values()].sort((a, b) => b.times - a.times) }
    })
    .sort((a, b) => b.count - a.count)
}
