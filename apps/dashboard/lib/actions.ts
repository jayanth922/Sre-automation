// What the agent ran, action by action: what each one did, what it found or
// why it did not happen, and who allowed it. Built only from recorded facts;
// a result nobody confirmed is never worded as done.

import { type FixPhase, NO_WRITE, actionText } from "./account.ts"
import { sentences } from "./plain.ts"
import type { ActReport, ActionReport, LiveResult } from "./why.ts"

type Obj = Record<string, unknown>

export interface RanAction {
  title: string
  state: { label: string; tone: "ok" | "warn" | "crit" | "neutral" }
  /** What it did, found, or why it did not happen. */
  points: string[]
  permission?: string
  /** The agent's own reason, from its plan. */
  why: string[]
  /** What an escalation asks a person to do. */
  asks: string[]
  link?: string
  command?: string
  raw?: string
}

const obj = (v: unknown): Obj => (v && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : {})
const str = (v: unknown): string => (typeof v === "string" ? v.trim() : typeof v === "number" ? String(v) : "")
const upper = (t: string) => t.charAt(0).toUpperCase() + t.slice(1)
const SECRET = /pass|secret|token|key|cred|auth/i

/** The tool's own answer, inside whatever sentence the executor put before it. */
function payloadOf(detail: string): Obj {
  const at = detail.indexOf("{")
  if (at < 0) return {}
  try {
    return obj(JSON.parse(detail.slice(at)))
  } catch {
    return {}
  }
}

/** The stored result laid out to read, with secret-named settings hidden. */
function rawText(detail: string): string {
  const at = detail.indexOf("{")
  const hide = (k: string, v: unknown) =>
    k === "env" ? Object.fromEntries(Object.entries(obj(v)).map(([n, x]) => [n, x !== null && SECRET.test(n) ? "(hidden)" : x])) : v
  try {
    return detail.slice(0, at) + JSON.stringify(JSON.parse(detail.slice(at)), hide, 2)
  } catch {
    return detail
  }
}

/** "memory limit from 512Mi to 1Gi" for each entry of `after`. */
function changes(after: Obj, before: Obj, what: (k: string) => string): string[] {
  return Object.entries(after).map(([k, v]) => {
    if (SECRET.test(k)) return `${upper(what(k))} changed (value hidden)`
    const now = v === null ? "removed" : str(v)
    const was = str(before[k])
    return upper(was ? `${what(k)} from ${was} to ${now}` : v === null ? `${what(k)} removed` : `${what(k)} set to ${now}`)
  })
}

function inspected(p: Obj): string[] {
  const out: string[] = []
  const containers = Array.isArray(p.containers) ? p.containers.map(obj) : []
  for (const c of containers) {
    const name = containers.length > 1 ? `${str(c.container)}: ` : ""
    const elsewhere = Array.isArray(c.indirected_env) ? c.indirected_env : []
    for (const [k, v] of Object.entries(obj(c.env))) {
      out.push(
        v !== null && SECRET.test(k) ? `${name}${k} is set (value hidden)`
          : v !== null ? `${name}${k} is ${str(v) || "empty"}`
          : elsewhere.includes(k) ? `${name}${k} comes from a ConfigMap or Secret, so its value is not shown`
            : `${name}${k} is set, but its value is not shown`,
      )
    }
    const limits = Object.entries(obj(c.limits)).map(([k, v]) => `${str(v)} ${k === "cpu" ? "CPU" : k}`)
    out.push(limits.length ? `${name}Limited to ${limits.join(" and ")}` : `${name}No CPU or memory limit`)
  }
  if (typeof p.replicas === "number") out.push(`Set to run ${p.replicas} ${p.replicas === 1 ? "copy" : "copies"}`)
  return out
}

/** What an action changes, from its plan and, once it ran, the tool's answer. */
function effect(type: string, params: Obj, p: Obj, done: boolean): string[] {
  const bound = obj(params.precondition)
  switch (type) {
    case "rollback": {
      const b = obj(params.rollback_binding)
      const [from, to, named] = [str(b.expected_revision), str(b.to_revision), str(params.target_revision)]
      const out: string[] = []
      if (from && to) out.push(`${done ? "Went" : "Goes"} back from revision ${from} to revision ${to}`)
      if (to && named && named !== to) {
        out.push(`The agent’s plan named revision ${named}. A fixed safety rule chose ${to} instead`)
      }
      for (const [c, image] of Object.entries(obj(b.to_images))) {
        const now = str(obj(b.expected_images)[c])
        if (now && now !== image) out.push(`Image from ${now} to ${str(image)}`)
      }
      return out
    }
    case "restart":
      return [`${done ? "Replaced" : "Replaces"} its running copies. Its version and settings stay the same`]
    case "scale": {
      const from = str(bound.expected_replicas) || str(p.expected_replicas)
      const to = str(p.replicas) || str(params.replicas)
      return from && to ? [`From ${from} to ${to} ${to === "1" ? "copy" : "copies"}`] : []
    }
    case "patch":
    case "config_change":
      return [
        ...changes(obj(p.limits), obj(bound.prior_limits), (k) => `${k === "cpu" ? "CPU" : k} limit`),
        ...changes(obj(p.env), obj(bound.prior_env), (k) => k),
      ]
    case "recreate_pod":
      return [`${done ? "Deleted" : "Deletes"} the pod so Kubernetes starts a fresh one`]
    case "revert_commit":
    case "revert_pr":
      return done ? ["Opened a pull request. The code changes only when a person merges it"] : []
    default:
      return []
  }
}

/** The human part of "code: text" or of a tool's JSON answer. */
function reasonOf(detail: string): string {
  const p = payloadOf(detail)
  const said = str(p.reason) || str(p.detail) || str(p.note)
  return upper(said || (detail.includes("{") ? "The tool gave no reason" : detail.replace(/^[a-z_]+: /, "")))
}

function permission(plan: ActionReport | undefined, type: string, approved: string | undefined): string | undefined {
  if (type === "inspect") return "Read only, so it needed no approval."
  if (type === "escalate") return "It only sends a message, so it needed no approval."
  if (plan?.decision === "autonomous") return "The safety policy allowed it without approval."
  return plan?.decision === "requires_approval" ? approved : undefined
}

/** An approved plan whose results are not in yet. The report arrives in one
 *  piece at the end, so which action is running right now is not known. */
const APPROVED: Partial<Record<NonNullable<FixPhase>, RanAction["state"]>> = {
  running: { label: "Approved, running", tone: "neutral" },
  unreported: { label: "Approved, no result recorded", tone: "neutral" },
}

const EXPIRED: RanAction["state"] = { label: "Approval expired", tone: "neutral" }

const PLANNED: Record<string, RanAction["state"]> = {
  requires_approval: { label: "Needs approval", tone: "warn" },
  autonomous: { label: "Allowed", tone: "neutral" },
  blocked: { label: "Blocked", tone: "crit" },
}

function one(plan: ActionReport | undefined, live: LiveResult | undefined, started: boolean, approved?: string, phase: FixPhase = null): RanAction {
  const act = { action_type: live?.action_type ?? plan?.action_type, target: live?.target ?? plan?.target }
  const type = (act.action_type ?? "").toLowerCase()
  const params = obj(plan?.parameters)
  const detail = str(live?.detail)
  const p = payloadOf(detail)
  const status = (live?.status ?? "").toUpperCase()
  const done = /^(EXECUTED|SUCCESS|OK)$/.test(status)
  const link = str(p.pr_url)
  const base = {
    title: upper(actionText(act, done ? "done" : "todo")),
    why: sentences(str(params.reason) || str(params.purpose)),
    asks: str(params.what_a_human_must_do).split(/(?:^|\s)\d+\)\s+/).map((s) => s.trim()).filter(Boolean),
    link: /^https:\/\//.test(link) ? link : undefined,
    command: str(live?.command) || str(plan?.command) || undefined,
    raw: detail.includes("{") ? rawText(detail) : undefined,
  }

  if (!live) {
    if (started) return { ...base, state: { label: "Not run", tone: "neutral" }, points: ["It was in the plan, but no result was recorded"] }
    const said = phase ? APPROVED[phase] : undefined
    return {
      ...base,
      state: phase === "expired" && plan?.decision === "requires_approval" ? EXPIRED : said && plan?.decision !== "blocked" ? said : PLANNED[plan?.decision ?? ""] ?? { label: "Planned", tone: "neutral" },
      points: effect(type, params, p, false),
      permission: said ? permission(plan, type, approved) : undefined,
    }
  }
  if (done && detail.startsWith(NO_WRITE)) {
    return {
      ...base,
      title: upper(actionText(act, "todo")),
      state: { label: "Nothing to change", tone: "neutral" },
      points: ["It was already in the approved state, so nothing was written"],
      permission: permission(plan, type, approved),
    }
  }
  if (done) {
    const points = type === "inspect" ? inspected(p) : effect(type, params, p, true)
    // A tool that answers in a sentence has already said it plainly.
    if (points.length === 0 && detail && !detail.includes("{")) points.push(upper(detail.replace(/\.$/, "")))
    return { ...base, state: { label: "Done", tone: "ok" }, points, permission: permission(plan, type, approved) }
  }
  if (status === "ERROR" || /^(FAILED|FAILURE|UNHEALTHY)$/.test(status)) {
    const harmless = type === "inspect" || type === "escalate"
    return {
      ...base,
      state: { label: harmless ? "Failed" : "Not confirmed", tone: "crit" },
      points: [reasonOf(detail), ...(harmless ? [] : ["It may or may not have taken effect. Check the service before trying again"])],
    }
  }
  return {
    ...base,
    state: status === "REFUSED" || status === "DENIED"
      ? { label: "Refused", tone: "warn" }
      : { label: upper((status || "no result").toLowerCase().replace(/_/g, " ")), tone: "warn" },
    points: detail ? [reasonOf(detail)] : [],
  }
}

/** Every action in the order it ran, then any the plan held that never did.
 *  `approved` says who allowed the ones that needed it; `phase` where that
 *  approval stands, for a plan with no results. */
export function ranActions(report: ActReport | null, approved?: string, phase: FixPhase = null): { ran: boolean; actions: RanAction[] } {
  const plans = [...(report?.action_reports ?? [])]
  const live = report?.live_results ?? []
  if (live.length === 0) return { ran: false, actions: plans.map((a) => one(a, undefined, false, approved, phase)) }
  const actions = live.map((r) => {
    const at = plans.findIndex((a) => a.action_type === r.action_type && a.target === r.target)
    return one(at < 0 ? undefined : plans.splice(at, 1)[0], r, true, approved)
  })
  return { ran: true, actions: [...actions, ...plans.map((a) => one(a, undefined, true))] }
}
