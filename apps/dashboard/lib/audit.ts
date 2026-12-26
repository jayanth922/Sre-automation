// An audit row as a sentence: who did what, to what, and what let it happen.
// Everything comes from the stored row; anything it lacks is left out rather
// than assumed, and the raw record stays one click away on the page.

import type { AuditEvent } from "./console.ts"
import { actionText } from "./account.ts"

export interface AuditDetails {
  incidentId: string | null
  /** A plain sentence stored with the row (user actions). */
  line: string | null
  command: string | null
  /** What allowed the action, in words. Null when the row does not say. */
  permission: string | null
  json: Record<string, unknown> | null
}

const NONE: AuditDetails = { incidentId: null, line: null, command: null, permission: null, json: null }

/** Agent actions store the executor's JSON record; user actions a plain sentence. */
export function readDetails(raw: string | null): AuditDetails {
  if (!raw) return NONE
  try {
    const parsed: unknown = JSON.parse(raw)
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const d = parsed as Record<string, unknown>
      const str = (k: string) => (typeof d[k] === "string" && d[k] ? (d[k] as string) : null)
      const gate = str("gate_decision")
      const mode = str("mode")
      // An approved plan and a live run are what "approved before it ran" means;
      // only the exceptions need saying.
      const words = [
        d.human_approved === true ? "Approved before it ran" : d.human_approved === false ? "Ran without an approval" : null,
        gate !== null && !(d.human_approved === true && /^approved$/i.test(gate)) && `plan decision: ${gate.toLowerCase().replace(/_/g, " ")}`,
        mode !== null && !/^live$/i.test(mode) && `mode: ${mode.toLowerCase().replace(/_/g, " ")}`,
      ].filter((w): w is string => typeof w === "string")
      return {
        incidentId: str("incident_id"),
        line: null,
        command: str("command"),
        permission: words.length ? words.join(", ") : null,
        json: d,
      }
    }
  } catch {
    // Not JSON: a plain sentence, shown as written.
  }
  // Rows written before the lock was recorded in words.
  const lock = /^Lock set to (True|False)$/.exec(raw)
  return { ...NONE, line: lock ? `Turned ${lock[1] === "True" ? "on" : "off"}` : raw }
}

const DONE = /^(EXECUTED|SUCCESS)$/i
const REFUSED = /^(REFUSED|BLOCKED|DENIED)$/i

const EVENTS: Record<string, string> = {
  USER_PASSWORD_CHANGED: "changed their password",
  ORG_INVITATION_CREATED: "created an invitation",
  ORG_INVITATION_REVOKED: "revoked an invitation",
  ORG_INVITATION_ACCEPTED: "accepted an invitation",
  ORG_SLACK_CONNECTED: "connected Slack",
  ORG_LANGFUSE_CONNECTED: "connected Langfuse",
  EMERGENCY_LOCK_TOGGLE: "switched the emergency lock",
  LIVE_FIXES_TOGGLE: "switched whether the agent runs fixes",
  CLUSTER_SETTINGS_CHANGED: "changed the settings",
  SLO_CREATED: "added an SLO",
  SLO_CHANGED: "edited an SLO",
  SLO_DELETED: "deleted an SLO",
}

const AGENT_ACTIONS = new Set(["rollback", "restart", "scale", "recreate_pod", "patch", "config_change", "revert_commit", "escalate", "inspect"])

export interface AuditSentence {
  who: "agent" | "person" | "wait"
  actor: string
  /** Reads on from the actor: "restarted orders-api". */
  did: string
  done: boolean
}

export function auditSentence(a: Pick<AuditEvent, "action_type" | "actor_type" | "actor_id" | "resource_target" | "outcome">): AuditSentence {
  const isAgent = /^agent$/i.test(a.actor_type ?? "")
  const isUser = /^user$/i.test(a.actor_type ?? "")
  const actor = isAgent ? "Sentinel" : (a.actor_id ?? a.actor_type ?? "An unnamed actor")
  const outcome = a.outcome ?? ""
  const done = DONE.test(outcome)
  const type = a.action_type.toLowerCase()
  const act = { action_type: type, target: a.resource_target ?? undefined }
  let did: string
  if (EVENTS[a.action_type]) did = done || !outcome ? EVENTS[a.action_type] : `${EVENTS[a.action_type]} (${outcome.toLowerCase()})`
  else if (AGENT_ACTIONS.has(type)) {
    did = done
      ? actionText(act, "done")
      : REFUSED.test(outcome)
        ? `was refused when it tried to ${actionText(act, "todo")}`
        : `tried to ${actionText(act, "todo")}`
  } else {
    did = `${done ? "ran" : "tried to run"} ${type.replace(/_/g, " ")}${a.resource_target ? ` on ${a.resource_target}` : ""}`
  }
  return { who: isAgent ? "agent" : isUser ? "person" : "wait", actor, did, done }
}

export function outcomeTone(outcome: string | null): string {
  if (!outcome) return "neutral"
  if (DONE.test(outcome)) return "ok"
  if (REFUSED.test(outcome) || /^(FAILED|ERROR)$/i.test(outcome)) return "crit"
  return "neutral"
}

/** Newest first, grouped by UTC day, keeping the order given. */
export function byDay<T extends { timestamp: string }>(rows: readonly T[]): { day: string; rows: T[] }[] {
  const out: { day: string; rows: T[] }[] = []
  for (const r of rows) {
    const t = new Date(r.timestamp)
    const day = Number.isNaN(t.getTime())
      ? "Date not recorded"
      : t.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" })
    const last = out[out.length - 1]
    if (last?.day === day) last.rows.push(r)
    else out.push({ day, rows: [r] })
  }
  return out
}

export interface AuditFact {
  label: string
  text: string
  /** The text is a command, to be shown as one. */
  code?: boolean
}

export interface AuditReading {
  container: string
  rows: { name: string; value: string }[]
}

export interface AuditRecord {
  facts: AuditFact[]
  /** What a read-only look returned, one entry per container. */
  readings: AuditReading[]
}

type Obj = Record<string, unknown>
const obj = (v: unknown): Obj => (v && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : {})
const word = (v: unknown): string | null => (typeof v === "string" && v.trim() ? v.trim() : typeof v === "number" ? String(v) : null)
const copies = (n: string) => `${n} ${n === "1" ? "copy" : "copies"}`

function clock(v: unknown): string | null {
  const t = typeof v === "string" ? new Date(v) : null
  return t && !Number.isNaN(t.getTime()) ? `${t.toISOString().slice(11, 19)} UTC` : null
}

function executionDetail(v: unknown): Obj {
  if (typeof v !== "string") return obj(v)
  try {
    return obj(JSON.parse(v))
  } catch {
    // A refusal or failure stores a plain sentence here.
    return v.trim() ? { detail: v.trim() } : {}
  }
}

/** The stored record as labelled lines. A line the record cannot support is left out. */
export function auditRecord(d: Record<string, unknown>): AuditRecord {
  const params = obj(d.parameters)
  const ran = executionDetail(d.execution_detail)
  const type = word(d.action_type)?.toLowerCase()
  const applied = ran.applied === true
  const readOnly = ran.mutated === false
  const facts: AuditFact[] = []
  const add = (label: string, text: string | null, code = false) => {
    if (text) facts.push(code ? { label, text, code } : { label, text })
  }

  add("Why", word(params.reason) ?? word(params.purpose) ?? word(params.note) ?? "No reason was stored with this action.")

  const bound = obj(params.rollback_binding)
  const before = Object.keys(bound).length ? bound : obj(params.precondition)
  if (readOnly) add("What changed", "Nothing. Sentinel only read the settings.")
  else if (ran.dry_run === true) add("What changed", "Nothing. This was a trial run.")
  else if (applied && type === "scale") {
    const from = word(params.current_replicas) ?? word(before.expected_replicas)
    const to = word(ran.replicas) ?? word(params.replicas)
    add("What changed", to && (from ? `${copies(from)} became ${to}.` : `The service was set to ${copies(to)}.`))
  } else if (applied && type === "rollback") {
    const from = word(bound.expected_revision)
    const to = word(bound.to_revision)
    add("What changed", from && to ? `Version ${from} was replaced by version ${to}.` : "The service went back to an earlier version.")
  } else if (applied && type === "restart") add("What changed", "Every running copy was replaced with a new one. The version and settings stayed the same.")

  const seen = word(before.expected_revision) ? `version ${word(before.expected_revision)}` : word(before.expected_replicas) ? copies(word(before.expected_replicas)!) : null
  const at = clock(before.observed_at)
  if (seen) add("Safety check", `The service was running ${seen}${at ? ` at ${at}` : ""}. The change was allowed only if that was still true.`)

  const status = word(ran.status)
  const detail = word(ran.error) ?? word(ran.detail)
  if (applied) add("Result", "The cluster accepted the change.")
  else if (!readOnly && (status || detail)) add("Result", [status && !/^ok$/i.test(status) ? status : null, detail].filter(Boolean).join(": ") || null)

  if (applied) add("To undo it", word(d.rollback_command), true)

  const readings: AuditReading[] = []
  if (readOnly && Array.isArray(ran.containers)) {
    for (const c of ran.containers.map(obj)) {
      const rows: { name: string; value: string }[] = []
      const row = (name: string, value: string | null) => { if (value) rows.push({ name, value }) }
      const [limits, requests] = [obj(c.limits), obj(c.requests)]
      const share = (k: string) => {
        const [r, l] = [word(requests[k]), word(limits[k])]
        return [r && `${r} reserved`, l && `${l} at most`].filter(Boolean).join(", ") || null
      }
      row("Copies running", word(ran.replicas))
      row("Image", word(c.image))
      row("CPU", share("cpu"))
      row("Memory", share("memory"))
      const elsewhere = new Set(Array.isArray(c.indirected_env) ? c.indirected_env : [])
      for (const [k, v] of Object.entries(obj(c.env))) {
        row(k, elsewhere.has(k) ? "Set in a ConfigMap or secret, so its value was not read" : v === "" ? "Empty" : word(v) ?? (typeof v === "boolean" ? String(v) : "No value"))
      }
      readings.push({ container: word(c.container) ?? "Container", rows })
    }
  }
  return { facts, readings }
}
