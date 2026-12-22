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
  return { ...NONE, line: raw }
}

const DONE = /^(EXECUTED|SUCCESS)$/i
const REFUSED = /^(REFUSED|BLOCKED|DENIED)$/i

const EVENTS: Record<string, string> = {
  USER_PASSWORD_CHANGED: "changed their password",
  ORG_INVITATION_CREATED: "created an invitation",
  ORG_INVITATION_REVOKED: "revoked an invitation",
  ORG_INVITATION_ACCEPTED: "accepted an invitation",
  EMERGENCY_LOCK_TOGGLE: "switched the emergency lock",
}

const AGENT_ACTIONS = new Set(["rollback", "restart", "scale", "recreate_pod", "patch", "config_change", "revert_commit", "escalate", "inspect"])

export interface AuditSentence {
  who: "agent" | "person" | "wait"
  actor: string
  /** Reads on from the actor: "restarted payment-service". */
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
