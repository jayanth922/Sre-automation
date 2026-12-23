// An answer from "Ask the metrics" in words: what was read, for whom and over
// which period, so a question it understood differently is easy to spot.

import type { NLQueryResult } from "./console.ts"

export interface Reading {
  name: string | null
  value: number
}

/** Readings, highest first. */
export function readings(a: Pick<NLQueryResult, "data">): Reading[] {
  if (!Array.isArray(a.data)) return []
  return (a.data as { metric?: Record<string, string>; value?: [number, string] }[])
    .map((r) => ({
      name: Object.entries(r.metric ?? {}).filter(([k]) => k !== "__name__").map(([, v]) => v).join(", ") || null,
      value: Number(r.value?.[1]),
    }))
    .filter((r) => Number.isFinite(r.value))
    .sort((x, y) => y.value - x.value)
}

const UNITS: Record<string, string> = { m: "minute", h: "hour", d: "day" }

export function periodText(window: string | null | undefined): string {
  const m = /^(\d+)([mhd])$/.exec(window ?? "")
  if (!m) return ""
  const n = Number(m[1])
  return n === 1 ? `the last ${UNITS[m[2]]}` : `the last ${n} ${UNITS[m[2]]}s`
}

const small = (v: number) => (v === 0 ? "0" : v < 0.01 ? "under 0.01" : String(Number(v.toFixed(2))))

export function valueText(a: Pick<NLQueryResult, "kind" | "unit">, v: number): string {
  switch (a.kind) {
    case "error_rate":
    case "cpu":
      return `${small(v)}%`
    case "latency":
      return `${Math.round(v).toLocaleString("en-US")} ms`
    case "error_count":
    case "request_count":
      return Math.round(v).toLocaleString("en-US")
    case "traffic":
      return `${small(v)} per second`
    default:
      return a.unit ? `${small(v)} ${a.unit}` : small(v)
  }
}

/** What each number in a by-service answer is. */
export function measureText(a: Pick<NLQueryResult, "kind" | "quantile">): string {
  switch (a.kind) {
    case "error_rate": return "Requests that failed"
    case "error_count": return "Failed requests"
    case "request_count": return "Requests"
    case "traffic": return "Requests"
    case "latency": return `${Math.round((a.quantile ?? 0.95) * 100)}% of requests finish within`
    default: return "Value"
  }
}

/** The answer as one sentence, or null when nothing was read. */
export function answerSentence(a: NLQueryResult): string | null {
  const rows = readings(a)
  if (!rows.length) return null
  const { name, value } = rows[0]
  const v = valueText(a, value)
  const over = a.window ? ` over ${periodText(a.window)}` : ""
  const share = Math.round((a.quantile ?? 0.95) * 100)
  if (a.by_service && rows.length > 1) {
    if (value === 0) return `${a.kind === "error_rate" || a.kind === "error_count" ? "No service failed a request" : "No service had any requests"}${over}.`
    // Services that read the same once rounded share first place: naming one
    // would claim a difference the table below does not show.
    const fastest = a.kind === "latency" && /\bfastest\b/i.test(a.question)
    const top = fastest ? valueText(a, rows[rows.length - 1].value) : v
    const tied = rows.filter((r) => valueText(a, r.value) === top).map((r) => r.name)
    if (tied.length === rows.length) return `All ${rows.length} services read the same: ${top}${over}.`
    const one = tied.length === 1
    const who = one ? tied[0] : `${tied.slice(0, -1).join(", ")} and ${tied[tied.length - 1]}`
    const each = one ? "" : " each"
    const are = one ? "is" : "are"
    switch (a.kind) {
      case "error_rate": return `${who} failed most often: ${top} of ${one ? "its" : "their"} requests${each}${over}.`
      case "error_count": return `${who} failed the most requests: ${top}${each}${over}.`
      case "latency": return `${who} ${are} ${fastest ? "fastest" : "slowest"}: ${share}% of ${one ? "its" : "their"} requests finished within ${top}${over}.`
      case "request_count": return `${who} had the most requests: ${top}${each}${over}.`
      default: return `${who} ${are} busiest, with ${top.replace(" per second", " requests per second")}${each}${over}.`
    }
  }
  const who = a.service ?? (a.by_service ? name : null)
  const whose = who ? `${who} requests` : "all requests in the cluster"
  switch (a.kind) {
    case "error_rate": return value === 0 ? `None of ${who ? `the ${whose}` : whose} failed${over}.` : `${v[0] === "u" ? "U" + v.slice(1) : v} of ${whose} failed${over}.`
    case "error_count": return `${v === "0" ? "No" : v} ${who ? `${who} ` : ""}request${v === "1" ? "" : "s"} failed${who ? "" : " in the whole cluster"}${over}.`
    case "latency": return `${share}% of ${whose} finished within ${v}${over}.`
    case "request_count": return `${who ?? "The whole cluster"} had ${v} request${v === "1" ? "" : "s"}${over}.`
    case "traffic": return `${who ?? "The whole cluster"} served ${v.replace(" per second", " requests per second")} on average${over}.`
    case "cpu": return `CPU in use across the cluster is ${v}.`
    case "memory": return `The cluster's saved memory query reads ${v}.`
    default: return v
  }
}
