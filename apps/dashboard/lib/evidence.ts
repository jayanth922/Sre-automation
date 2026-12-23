// What a specialist checked and what came back, in words. Everything here is
// read from the stored exchange: a result that cannot be read is said to be
// unreadable, and an answer that cannot be tied to its question is not guessed.

import type { EvidenceDetail } from "./why.ts"

export type CheckState = "ok" | "empty" | "refused" | "failed" | "unknown"

export interface Check {
  key: string
  tool: string
  state: CheckState
  asked: string
  answer: string[]
  /** The exact query or arguments, for anyone who wants to run it again. */
  query: string
  /** The answer as the tool gave it. */
  raw: string
  omitted: number
}

type Obj = Record<string, unknown>

// ---------------------------------------------------------------------------
// Reading what was stored: JSON or a Python repr, possibly cut at a limit
// ---------------------------------------------------------------------------

const ESC: Record<string, string> = { n: "\n", t: "\t", r: "\r", b: "\b", f: "\f" }

/** Reads as much of a JSON or Python literal as is there. `complete` is false
 *  when the text was cut, or went on with something that is not a literal. */
export function readLiteral(src: string, from = 0): { value: unknown; complete: boolean } {
  let i = from
  let complete = true
  const space = () => { while (/\s/.test(src[i] ?? "")) i++ }

  const str = (): string => {
    const quote = src[i++]
    let out = ""
    while (i < src.length) {
      const c = src[i++]
      if (c === quote) return out
      if (c !== "\\") { out += c; continue }
      const e = src[i++] ?? ""
      const width = e === "u" ? 4 : e === "x" ? 2 : 0
      if (width) {
        const hex = src.slice(i, i + width)
        if (!/^[0-9a-f]+$/i.test(hex) || hex.length < width) { complete = false; return out }
        out += String.fromCharCode(parseInt(hex, 16))
        i += width
      } else out += ESC[e] ?? e
    }
    complete = false
    return out
  }

  const value = (): unknown => {
    space()
    const c = src[i]
    if (c === '"' || c === "'") return str()
    if (c === "[" || c === "{") {
      const close = c === "[" ? "]" : "}"
      const list: unknown[] = []
      const obj: Obj = {}
      i++
      while (complete) {
        space()
        if (src[i] === close) { i++; break }
        if (src[i] === ",") { i++; continue }
        if (i >= src.length) { complete = false; break }
        if (c === "[") {
          const v = value()
          if (v !== undefined) list.push(v)
          continue
        }
        const k = value()
        space()
        if (!complete || src[i] !== ":") { complete = false; break }
        i++
        const v = value()
        if (v !== undefined) obj[String(k)] = v
      }
      return c === "[" ? list : obj
    }
    const word = /^(?:-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|[A-Za-z]+)/.exec(src.slice(i, i + 40))?.[0]
    if (word !== undefined) {
      if (/^[-\d]/.test(word)) { i += word.length; return Number(word) }
      const lit = { true: true, True: true, false: false, False: false, null: null, None: null }[word]
      if (lit !== undefined) { i += word.length; return lit }
    }
    complete = false
    return undefined
  }

  return { value: value(), complete }
}

const obj = (v: unknown): Obj => (v && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : {})
const objs = (v: unknown): Obj[] => (Array.isArray(v) ? v.map(obj) : [])
const str = (v: unknown): string => (typeof v === "string" ? v.trim() : "")
const count = (v: unknown): number | null => (typeof v === "number" ? v : null)

/** The payload inside a result, past the content blocks MCP wraps it in. */
export function resultText(stored: string): string {
  const at = /^\s*(?:content=)?\[\s*\{\s*(['"])type\1\s*:\s*(['"])text\2\s*,\s*(['"])text\3\s*:\s*(?=['"])/.exec(stored)
  return at ? String(readLiteral(stored, at[0].length).value ?? "") : stored
}

// ---------------------------------------------------------------------------
// Words
// ---------------------------------------------------------------------------

const s = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`
const human = (t: string) => t.replace(/[_-]+/g, " ").trim()
const code = (t: string) => `\`${t.replace(/`/g, "'")}\``
const clip = (t: string, n = 160) => (t.length > n ? `${t.slice(0, n).trimEnd()}…` : t)

function clock(v: unknown): string {
  const m = /T?(\d\d:\d\d)(?::\d\d)?/.exec(String(v ?? "").replace(/^\d{4}-\d\d-\d\d/, ""))
  return m ? m[1] : ""
}

function when(a: Obj): string {
  const [start, end] = [a.start_time ?? a.since, a.end_time ?? a.until]
  const day = (v: unknown) => /^\d{4}-(\d\d-\d\d)/.exec(String(v ?? ""))?.[1] ?? ""
  const days = day(start) && day(end) && day(start) !== day(end)
  const from = clock(start) && `${days ? `${day(start)} ` : ""}${clock(start)}`
  const to = clock(end) && `${days ? `${day(end)} ` : ""}${clock(end)}`
  return from && to ? `, ${from} to ${to} UTC` : from ? `, from ${from} UTC` : ""
}

export function figure(v: unknown): string {
  const n = Number(v)
  if (v === null || v === "" || !Number.isFinite(n)) return String(v)
  if (n === 0) return "0"
  if (Math.abs(n) >= 1000) return n.toLocaleString("en-US", { maximumFractionDigits: 0 })
  return String(Number(n.toPrecision(3)))
}

const selector = (q: string, keys = "service|app|job|pod|container|deployment") =>
  new RegExp(`\\b(?:${keys})\\s*=~?\\s*"([^"]+)"`).exec(q)?.[1].replace(/(\.\*|-\.\*)$/, "") ?? ""

/** Labels that say where a series was scraped, not what it measures. */
const PLUMBING = new Set(["__name__", "instance", "job", "namespace", "exported_namespace", "exported_job", "pod", "container", "uid", "service", "node", "endpoint"])

const metricName = (n: string) => human(n.replace(/_(total|bucket|count|sum)$/, "")).replace(/\bhttp\b/g, "HTTP").replace(/\bdb\b/g, "database").replace(/\bcpu\b/g, "CPU")

/** The metrics a PromQL query reads: names followed by a selector or a range,
 *  else the only bare name in it. */
function metrics(q: string): string {
  const bare = q.replace(/"[^"]*"/g, '""')
  const names = [...bare.matchAll(/\b([a-zA-Z_:][\w:]*)\s*(?=[{[])/g)].map((m) => m[1])
  const list = names.length ? names : /^[\w:]+$/.test(bare.trim()) ? [bare.trim()] : []
  const found = [...new Set(list.map(metricName))]
  const share = found.length === 2 && /\)?\s*\/\s*/.test(bare) && /errors$/.test(found[0]) && /requests$/.test(found[1])
  return share ? `Share of ${found[1]} that failed` : found.join(" against ")
}

/** The text a LogQL query looks for. */
function sought(q: string): string {
  return [...q.matchAll(/\|[=~]\s*(?:"((?:[^"\\]|\\.)*)"|`([^`]*)`)/g)]
    .map((m) => (m[1] ?? m[2]).replace(/\\(.)/g, "$1").replace(/^\(\?i\)/, "").replace(/^\(([^()]*)\)$/, "$1"))
    .filter(Boolean).map((t) => code(clip(t, 60))).join(" and ")
}

const TOOL_WORDS: Record<string, string> = {
  list_metric_names: "Which metrics exist",
  get_service_topology: "Which services depend on which",
}

/** One line on what a call was for, from its arguments alone. */
export function asked(tool: string, a: Obj): string {
  const on = str(a.deployment_name) || str(a.involved_object_name) || str(a.service) || str(a.app)
  const q = str(a.query) || str(a.logql) || str(a.promql)
  switch (tool) {
    case "get_deployment_spec": return `How ${on || "the service"} is set up`
    case "get_rollout_history": return `What changed in the last releases of ${on || "the service"}`
    case "list_pods": {
      const label = /=(.+)$/.exec(str(a.label_selector))?.[1]
      return a.pod_ip ? `Which pod has the address ${str(a.pod_ip)}` : `Whether the pods${label ? ` of ${label}` : ""} are running`
    }
    case "get_pod_status": return `The state of pod ${str(a.pod_name)}`
    case "get_pod_logs": return `The last log lines of pod ${str(a.pod_name)}`
    case "list_events": return `Recent cluster events for ${on || "the namespace"}`
    case "get_golden_signals": return `Latency, traffic, errors and load of ${on || "the service"}`
    case "get_metric":
    case "get_metric_range": {
      const what = metrics(q)
      const who = selector(q)
      return `${what ? what.charAt(0).toUpperCase() + what.slice(1) : "A metric query"}${who ? ` for ${who}` : ""}${when(a)}`
    }
    case "get_error_logs": return `Error lines logged by ${on || "the service"}${when(a)}`
    case "query_logs":
    case "analyze_log_patterns": {
      const text = sought(q)
      const who = selector(q)
      return `Log lines${who ? ` from ${who}` : ""}${text ? ` containing ${text}` : ""}${when(a)}`
    }
    case "list_commits": return `Code changes${when(a)}`
    case "search_runbooks": return `Runbooks for “${str(a.alert_name) || q}”`
    case "get_runbook_content": return "The full text of a runbook"
  }
  const first = Object.values(a).find((v) => typeof v === "string" && v.length < 60)
  return `${TOOL_WORDS[tool] ?? human(tool).replace(/^./, (c) => c.toUpperCase())}${first ? ` (${first})` : ""}`
}

function series(rows: Obj[]): string[] {
  const out = rows.slice(0, 4).map((r) => {
    const name = Object.entries(obj(r.metric)).filter(([k]) => !PLUMBING.has(k)).map(([k, v]) => k === "reason" ? human(String(v)) : `${human(k)} ${v}`).join(", ")
    const pairs = (Array.isArray(r.values) ? r.values : Array.isArray(r.value) ? [r.value] : []) as unknown[][]
    const v = pairs.map((p) => Number(p?.[1])).filter(Number.isFinite)
    const lead = name ? `${clip(name, 80)}: ` : ""
    if (v.length === 0) return `${lead}no numbers`
    const [first, last, low, high] = [v[0], v[v.length - 1], Math.min(...v), Math.max(...v)]
    if (v.length === 1) return `${lead}${figure(last)}`
    if (figure(low) === figure(high)) return `${lead}stayed at ${figure(last)}`
    const ends = `${lead}went from ${figure(first)} to ${figure(last)}`
    if (high > Math.max(first, last)) return `${ends}, highest ${figure(high)}`
    if (low < Math.min(first, last)) return `${ends}, lowest ${figure(low)}`
    return ends
  }).map((t) => t.charAt(0).toUpperCase() + t.slice(1))
  if (rows.length > 4) out.push(`${rows.length - 4} more series`)
  return out
}

function pod(p: Obj): string {
  const boxes = objs(p.container_statuses)
  const restarts = boxes.reduce((n, c) => n + (count(c.restart_count) ?? 0), 0)
  const last = boxes.map((c) => obj(c.last_termination)).find((t) => t.reason || t.exit_code !== undefined)
  return [
    `${str(p.name) || "The pod"}: ${(str(p.phase) || "state not given").toLowerCase()}`,
    boxes.length ? (restarts ? `restarted ${s(restarts, "time")}` : "no restarts") : "",
    last ? `last stopped with ${[str(last.reason), last.exit_code !== undefined ? `exit code ${last.exit_code}` : ""].filter(Boolean).join(", ")}` : "",
  ].filter(Boolean).join(", ")
}

/** The message inside a log line, past the JSON a collector wraps it in. */
function logLine(raw: string): string {
  let text = raw.replace(/^\d{4}-\d\d-\d\dT[\d:.]+Z?\s+/, "")
  for (let i = 0; i < 3 && text.trim().startsWith("{"); i++) {
    const o = obj(readLiteral(text).value)
    const inner = str(o.message) || str(o.log)
    if (!inner) break
    text = inner
  }
  return clip(text.replace(/\s+/g, " ").trim())
}

function changes(rev: Obj): string[] {
  return objs(rev.changes_from_previous).flatMap((c) => {
    const env = Object.entries(obj(c.env_changed)).map(([k, v]) => {
      const e = obj(v)
      return `${code(k)} from ${e.from ?? "unset"} to ${e.to ?? "unset"}`
    })
    const other = Object.keys(c).filter((k) => !["container", "env_changed"].includes(k)).map((k) => human(k))
    return [...env, ...other]
  })
}

const MB = (v: string) => `${figure(Number(v) / 1e6)} MB`

/** One of the golden signals, from the tool's own summary line. */
function signal(t: string): string {
  const [, key, v, rest] = /^(\w+)=([-\d.e+]+)(.*)$/.exec(t) ?? []
  if (key === "latency_p99_seconds") return `99 in 100 requests took ${figure(v)} seconds or less${rest}`
  if (key === "traffic_rps") return `${figure(v)} requests a second${rest}`
  // Runs before 2026-12-23 called it errors_5xx_rps.
  if (key === "errors_rps" || key === "errors_5xx_rps") return `${figure(v)} failed requests a second${rest}`
  if (key === "saturation_ratio") return `Using ${figure(Number(v) * 100)}% of its capacity${rest}`
  if (key === "scrape_up") return Number(v) === 1 ? "Its metrics were being collected" : "Its metrics were not being collected"
  const load = /^saturation MEASURED: cpu_cores=(\S+) of limit ([^,\s]+), memory_bytes=(\S+) of limit (\S+)$/.exec(t)
  if (load) return `Using ${figure(load[1])} of ${load[2]} CPU cores and ${MB(load[3])} of ${MB(load[4])} memory`
  return clip(human(t), 200)
}

/** What came back, in a few points. Empty when this tool's answer has no
 *  short form; the caller then offers the answer itself. */
export function answered(tool: string, text: string): { state: CheckState; points: string[] } {
  const body = resultText(text)
  if (!/^\s*[[{]/.test(body)) return { state: "unknown", points: body.trim() ? [clip(body.trim(), 300)] : [] }
  const { value, complete } = readLiteral(body)
  const r = obj(value)
  const cut = complete ? "" : " at least"
  const ok = (points: string[]): { state: CheckState; points: string[] } => ({ state: points.length ? "ok" : "unknown", points: points.filter(Boolean) })
  const none = (point: string): { state: CheckState; points: string[] } => ({ state: "empty", points: [point] })

  switch (tool) {
    case "get_deployment_spec": {
      const out: string[] = []
      if (count(r.replicas) !== null) out.push(`${s(r.replicas as number, "copy", "copies")} wanted, on release ${r.revision ?? "not given"}`)
      if (r.last_rollout) out.push(`Last released ${String(r.last_rollout).slice(0, 10)} at ${clock(r.last_rollout)} UTC`)
      for (const c of objs(r.containers).slice(0, 2)) {
        const lim = obj(c.limits)
        if (lim.memory || lim.cpu) out.push(`Limits: ${[lim.memory && `memory ${lim.memory}`, lim.cpu && `CPU ${lim.cpu}`].filter(Boolean).join(", ")}`)
        const from = obj(c.env_sources)
        const env = Object.entries(obj(c.env))
        const known = env.filter(([, v]) => v !== null).slice(0, 6).map(([k, v]) => code(`${k}=${v}`))
        const hidden = env.filter(([, v]) => v === null).slice(0, 4).map(([k]) => `${code(k)}${from[k] ? ` (set in ${from[k]})` : ""}`)
        if (known.length) out.push(`Settings: ${known.join(", ")}`)
        if (hidden.length) out.push(`Settings it could not read: ${hidden.join(", ")}`)
      }
      return ok(out)
    }
    case "get_rollout_history":
      return ok(objs(r.revisions).filter((v) => count(v.revision) !== null && (complete || v.changes_from_previous)).slice(0, 3).map((v) => {
        const what = changes(v)
        return `Release ${v.revision}${v.current ? " (running now)" : ""}, ${String(v.created ?? "").slice(0, 10)} ${clock(v.created)} UTC: ${what.length ? `changed ${what.join(", ")}` : "no change of settings or image"}`
      }))
    case "list_pods": {
      const pods = objs(r.pods).filter((p) => p.name)
      if (count(r.count) === 0) return none("No pods matched.")
      return ok([...pods.slice(0, 4).map(pod), ...((count(r.count) ?? 0) > 4 ? [`${(r.count as number) - 4} more pods`] : [])])
    }
    case "get_pod_status": return ok(r.phase ? [pod(r)] : [])
    case "get_pod_logs": {
      const lines = str(r.content).split("\n").filter((l) => l.trim())
      if (lines.length === 0) return none("The pod had logged nothing.")
      return ok([`Read${cut} ${s(lines.length, "line")}`, `Latest shown: ${code(logLine(lines[complete ? lines.length - 1 : Math.max(0, lines.length - 2)]))}`])
    }
    case "list_events": {
      if (count(r.count) === 0) return none("No events are kept for it. The cluster deletes old events after about an hour.")
      const rows = objs(r.events).filter((e) => e.reason)
      const bad = rows.filter((e) => e.type === "Warning")
      const out = [`${s(count(r.count) ?? rows.length, "event")} on record`]
      for (const e of bad.slice(0, 3)) out.push(`Warning, ${human(str(e.reason).replace(/^Un(?=[A-Z])/, "un").replace(/([a-z])([A-Z])/g, "$1 $2").replace(/^un /, "un")).toLowerCase()}: ${clip(str(e.message), 140)}`)
      if (bad.length === 0) out.push(complete ? "None of them is a warning" : `No warning among the first ${rows.length}; the rest were too long to show here`)
      return ok(out)
    }
    case "get_golden_signals":
      return ok(str(r.summary).split(/;\s+/).filter(Boolean).slice(0, 5).map(signal))
    case "get_metric":
    case "get_metric_range": {
      const rows = objs(r.result)
      if (rows.length === 0) return complete || r.no_data ? none("Nothing was measured under this name. That is not a reading of zero.") : { state: "unknown", points: [] }
      return ok(series(rows))
    }
    case "get_error_logs":
    case "query_logs": {
      const n = count(r.count)
      const rows = Array.isArray(r.logs) ? r.logs.length : 0
      if (r.empty_result_reason || (complete && rows === 0)) {
        return none(r.empty_result_reason === "filters_excluded_all_lines"
          ? "No matching line. The service was logging, so this is a real absence."
          : r.selector_valid === false ? "No log stream has these labels, so this shows nothing either way." : "No matching line.")
      }
      const out = [r.limit_reached ? `Many lines matched; it read the newest ${n ?? (/newest (\d+)/.exec(str(r.partial_result))?.[1] ?? "ones")}` : n !== null ? `${s(n, "line")} matched` : "Lines matched"]
      if (r.first_match_in_window) out.push(`The first was at ${clock(r.first_match_in_window)} UTC${r.first_match_line ? `: ${code(logLine(str(r.first_match_line)))}` : ""}`)
      return ok(out)
    }
    case "analyze_log_patterns": {
      const total = count(r.total_logs)
      if (total === 0 || (total === null && r.empty_result_reason)) return none("No matching line.")
      const top = (Array.isArray(r.match_counts) && r.match_counts.length ? r.match_counts : Array.isArray(r.top_patterns) ? r.top_patterns : []).slice(0, 5).map((t) => {
        const o = obj(t)
        const c = o.count ?? (Array.isArray(t) ? t[1] : undefined)
        const name = o.match ?? o.pattern ?? o.value ?? (Array.isArray(t) ? t[0] : undefined)
        return name !== undefined && c !== undefined ? `${code(clip(Array.isArray(name) ? name.join(" ") : String(name), 70))}: ${s(Number(c), "time")}` : ""
      }).filter(Boolean)
      return ok([total !== null ? `Counted ${s(total, "line")}${r.limit_reached ? ", its limit" : ""}` : "", ...top].filter(Boolean))
    }
    case "list_commits": {
      const rows = objs(r.commits)
      if (rows.length === 0 && complete) return none("No code change landed in this time.")
      return ok([...rows.slice(0, 4).map((c) => `${code(str(c.sha).slice(0, 7) || "commit")} ${clip(str(c.message).split("\n")[0], 110)}`), ...(rows.length > 4 ? [`${rows.length - 4} more`] : [])])
    }
    case "search_runbooks": {
      const rows = objs(r.results).filter((x) => x.title)
      if (count(r.count) === 0) return none("No runbook matched.")
      return ok([`${s(count(r.count) ?? rows.length, "runbook")} found`, ...rows.slice(0, 3).map((x) => str(x.title))])
    }
    case "get_runbook_content": return ok(r.title ? [`Read “${str(r.title)}”`] : [])
  }
  const facts = Object.entries(r).filter(([, v]) => ["string", "number", "boolean"].includes(typeof v) && String(v).length < 160).slice(0, 4)
  return ok(facts.map(([k, v]) => `${human(k)}: ${v}`))
}

/** Why a call did not run, or did not work. */
export function whyNot(error: string): string {
  const t = error.replace(/\s+/g, " ").trim()
  if (/window is .*maximum (incident )?window is/i.test(t)) {
    const max = /maximum (?:incident )?window is (\d+):/.exec(t)?.[1]
    return `It asked for a longer stretch of time than it is allowed${max ? ` (${s(Number(max), "hour")} at most)` : ""}.`
  }
  if (/requires an incident target selector/i.test(t)) return "It did not say which service to look at, and it may only read the ones in this incident."
  return clip(t, 260)
}

function pythonArgs(args: Obj): string {
  return str(args.query) || str(args.logql) || Object.entries(args).filter(([, v]) => v !== null).map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join("\n")
}

function check(key: string, tool: string, args: Obj, result: string | null, error: string | null, refused: boolean, omitted = 0): Check {
  const base = { key, tool, asked: asked(tool, args), query: pythonArgs(args), raw: result ?? error ?? "", omitted }
  if (error !== null) return { ...base, state: refused ? "refused" : "failed", answer: [whyNot(error)] }
  if (result === null) return { ...base, state: "unknown", answer: [] }
  const a = answered(tool, result)
  return { ...base, raw: resultText(result), state: a.state, answer: a.points }
}

/** Every call of one specialist with its answer. Answers to calls made together
 *  arrive in any order, so each is tied by its call id. Older records carry no
 *  id: those are tied by what the answer repeats of the question, or by being
 *  the only one of its tool in that round, or by the call log, which keeps each
 *  call beside its answer; and otherwise not at all. */
export function checksFrom(d: Pick<EvidenceDetail, "messages" | "tool_failures">, log: readonly AuditLike[] = []): Check[] {
  const out: Check[] = []
  const failures = [...d.tool_failures]
  let open: { name: string; id?: string | null; args: Obj; slot: number }[] = []
  d.messages.forEach((m, i) => {
    if (m.tool_calls.length > 0) {
      open = m.tool_calls.map((c, j) => {
        const args = obj(readLiteral(c.arguments.text).value)
        out.push(check(`${i}.${j}`, c.name, args, null, null, false))
        return { name: c.name, id: c.id, args, slot: out.length - 1 }
      })
      return
    }
    if (!m.tool_name) return
    const same = open.filter((o) => o.name === m.tool_name)
    const body = obj(readLiteral(resultText(m.content.text)).value)
    const failed = m.tool_status === "error"
    const echoed = same.filter((o) => {
      const q = str(o.args.query) || str(o.args.logql)
      if (q && str(body.query)) return str(body.query) === q
      const name = str(o.args.deployment_name) || str(o.args.pod_name)
      return !!name && [str(body.name), str(body.pod_name)].includes(name)
    })
    const body0 = resultText(m.content.text).slice(0, 200)
    const logged = same.filter((o) => log.some((row) =>
      row.tool_name === o.name && !!row.result && resultText(row.result).startsWith(body0) && sameArgs(auditArgs(row), o.args)))
    const hit = (m.tool_call_id && same.find((o) => o.id === m.tool_call_id)) || (echoed.length === 1 ? echoed[0] : same.length === 1 ? same[0] : logged.length > 0 ? logged[0] : null)
    const at = failures.findIndex((f) => f.tool === m.tool_name)
    const failure = failed && at >= 0 ? failures.splice(at, 1)[0] : null
    const error = failed ? failure?.error || m.content.text : null
    const refused = failure?.kind === "call_not_run"
    if (hit) {
      out[hit.slot] = check(out[hit.slot].key, hit.name, hit.args, error === null ? m.content.text : null, error, refused, m.content.omitted_chars)
      open = open.filter((o) => o !== hit)
    } else {
      const loose = check(`${i}`, m.tool_name, {}, error === null ? m.content.text : null, error, refused, m.content.omitted_chars)
      out.push({ ...loose, asked: `An answer from ${human(m.tool_name)}. Which of its questions it belongs to was not recorded.` })
    }
  })
  return out
}

export interface AuditLike {
  id: string
  tool_name?: string | null
  tool_args?: string | null
  status?: string | null
  result?: string | null
  error_message?: string | null
}

function auditArgs(row: AuditLike): Obj {
  const read = obj(readLiteral(row.tool_args ?? "").value)
  return typeof read.name === "string" && read.args && typeof read.args === "object" ? obj(read.args) : read
}

/** The log keeps the call's own arguments and adds to them, never the reverse. */
const sameArgs = (logged: Obj, args: Obj) => Object.entries(args).every(([k, v]) => JSON.stringify(logged[k]) === JSON.stringify(v))

/** One row of the call log. Null for a row that is a line of prose. */
export function auditCheck(row: AuditLike): Check | null {
  const src = row.tool_args ?? ""
  if (!row.tool_name || (src && !src.trim().startsWith("{"))) return null
  const args = auditArgs(row)
  const refused = row.status === "REFUSED"
  const bad = refused || !!row.error_message || /^(ERROR|FAILED|FAILURE)$/.test(row.status ?? "")
  return check(row.id, row.tool_name, args, bad ? null : row.result ?? "", bad ? row.error_message || row.result || "No reason was recorded." : null, refused)
}
