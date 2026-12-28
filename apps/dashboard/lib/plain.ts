// An incident in words anyone can follow. The symptom comes from the alert's
// name, the rest from the recorded outcome. Nothing here rewrites the agent's
// report, so a line never says more than the record does.

import { type Incident, incidentName, incidentService } from "./console.ts"
import { type OutcomeLite, changesMade, askedForPerson } from "./account.ts"
import { plainText } from "./markdown.ts"

const cap = (t: string) => t.charAt(0).toUpperCase() + t.slice(1)

const shortName = (service: string) => service.replace(/-(service|svc)$/, "").replace(/[-_]/g, " ")

/** What was wrong, without metric names. Null when the alert's name is not one
 *  we can put in words; the title then has to speak for itself. */
export function symptom(title: string, over: boolean): string | null {
  const alert = title.replace(/^\[[^\]]+\]\s*/, "").trim()
  const service = incidentService(title)
  const who = service ? cap(shortName(service)) : null
  const be = over ? "was" : "is"
  // "BillingProviderDown", "BillingFailureSpike": the alert names what failed.
  const provider = /^([A-Z][a-z]+)ProviderDown$/.exec(alert)
  if (provider) return `The outside ${provider[1].toLowerCase()} provider ${be} down.`
  const spike = /^([A-Z][a-z]+)FailureSpike$/.exec(alert)
  if (spike) return `${spike[1]} failures ${over ? "were" : "are"} higher than usual.`
  if (!who || !/^[A-Z][A-Za-z0-9]+$/.test(alert)) return null
  if (/(ErrorRate|UnhandledErrors)$/.test(alert)) return `${who} ${be} returning too many errors.`
  if (/Latency$/.test(alert)) return `${who} ${be} slow to respond.`
  if (/SlowQueries$/.test(alert)) return `${who} ${be} slow at looking things up in its database.`
  if (/Memory(ApproachingLimit|High|Pressure)$/.test(alert)) return `${who} ${be} running out of memory.`
  if (/(CrashLooping|PodRestarting)$/.test(alert)) return `${who} kept crashing and restarting.`
  return null
}

/** `on` is the service acted on. */
const DID: Record<string, (on: string) => string> = {
  rollback: (on) => `put back an earlier release of ${on}`,
  restart: (on) => `restarted ${on}`,
  scale: (on) => `changed how many copies of ${on} run`,
  recreate_pod: (on) => `replaced a running copy of ${on}`,
  patch: (on) => `changed the settings of ${on}`,
  config_change: (on) => `changed the settings of ${on}`,
  revert_commit: (on) => `undid a code change in ${on}`,
}

/** What the agent changed, as "restarted orders-api". Null when it changed nothing. */
export function didText(outcome: OutcomeLite): string | null {
  const did = [...new Set(changesMade(outcome).map((a) =>
    DID[a.action_type ?? ""]?.(a.target ? shortName(a.target) : "the service") ?? "made a change"))]
  return did.length ? did.join(" and ") : null
}

/** What came of it. Null when this server does not send the outcome. */
export function outcomeText(inc: Pick<Incident, "status" | "summary" | "outcome">): string | null {
  switch (inc.status) {
    case "investigating": return "The agent is looking into it."
    case "awaiting_approval": return "The agent has a fix ready and needs a person to approve it."
    case "remediation_in_progress": return "The agent is applying a fix."
  }
  if (!inc.summary) return "The agent left no report."
  if (/^Investigation stopped\b/.test(inc.summary)) return "The agent was stopped before it finished."
  if (inc.outcome === undefined) return null
  if (inc.outcome === null) return "No fix is on record."
  const did = didText(inc.outcome)
  if (did) {
    const what = `The agent ${did}`
    const verdict = inc.outcome.verification?.status?.toUpperCase()
    if (verdict === "RESOLVED") return `${what}, and it recovered.`
    if (verdict === "FAILED") return `${what}, but that did not fix it.`
    return `${what}, but recovery was not confirmed.`
  }
  if (inc.outcome.pull_request) return "The agent opened a pull request with a tested code fix."
  return askedForPerson(inc.outcome)
    ? "The agent changed nothing and asked a person to step in."
    : "The agent changed nothing."
}

/** One line for a list. */
export function oneLine(inc: Pick<Incident, "title" | "status" | "summary" | "outcome">): string {
  const parts = [symptom(inc.title, inc.status === "resolved"), outcomeText(inc)].filter(Boolean)
  return parts.length ? parts.join(" ") : `${incidentName(inc.title)}.`
}

export interface ReportPart { heading: string; points: string[]; body: string }

const PLAIN_HEADING: Record<string, string> = {
  "what we saw": "What it saw",
  "most likely root cause": "What it thinks caused it",
  "why it happened": "How it got there",
  "next steps to resolve": "What it recommended",
}

/** The sentences of a paragraph. Never cuts inside code or brackets. */
export function sentences(text: string): string[] {
  const out: string[] = []
  let depth = 0
  let code = false
  let from = 0
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (c === "`") code = !code
    if (code) continue
    if (c === "(" || c === "[") depth++
    else if (c === ")" || c === "]") depth = Math.max(0, depth - 1)
    else if (/[.!?]/.test(c) && depth === 0) {
      const rest = text.slice(i + 1)
      if (!/^["”’]?\s+["“`*(]*[A-Za-z0-9]/.test(rest) || !/^["”’]?\s+(["“`*(]|[A-Z0-9]|[a-z]+-[a-z])/.test(rest)) continue
      if (/\b(e\.g|i\.e|vs|approx|etc|no)$/i.test(text.slice(from, i))) continue
      const end = /^["”’]/.test(rest) ? i + 2 : i + 1
      out.push(text.slice(from, end).trim())
      from = end
      i = end - 1
    }
  }
  const last = text.slice(from).trim()
  if (last) out.push(last)
  return out
}

/** The agent's report split at its own headings. Null when it is not laid out
 *  the usual way, so the caller shows it as written. */
export function reportParts(md: string): { short: string; parts: ReportPart[] } | null {
  const chunks = md.replace(/\r\n?/g, "\n").split(/^##[ \t]+(.+?)[ \t]*$/m)
  if (chunks[0].trim() || chunks.length < 5) return null
  let short = ""
  const parts: ReportPart[] = []
  for (let i = 1; i < chunks.length; i += 2) {
    const body = chunks[i + 1].trim()
    if (!body) continue
    if (/^tl;?dr$/i.test(chunks[i])) {
      short = body
      continue
    }
    const prose = !/^\s*([-*+]|\d+[.)])\s|^\s*(```|#|\|)/m.test(body)
    parts.push({
      heading: PLAIN_HEADING[chunks[i].toLowerCase()] ?? chunks[i],
      points: prose ? body.split(/\n\s*\n/).flatMap((p) => sentences(p.replace(/\s*\n\s*/g, " "))) : [],
      body,
    })
  }
  return plainText(short) && parts.length ? { short, parts } : null
}

export interface Step { lead: string; detail: string[] }

/** A numbered list of things to do, each split into the thing itself and the
 *  explanation behind it. Null when the text is not one flat list. */
export function stepsOf(body: string): { steps: Step[]; after: string } | null {
  const items: string[] = []
  const after: string[] = []
  let gap = false
  for (const line of body.split("\n")) {
    const item = /^\d+[.)]\s+(.*)$/.exec(line)
    if (item && !after.length) items.push(item[1].trim())
    else if (!line.trim()) { gap = true; continue }
    else if (!items.length || /^\s+([-*+]|\d+[.)])\s|^\s*(```|\|)/.test(line)) return null
    else if (/^\s/.test(line) || (!gap && !after.length)) items[items.length - 1] += ` ${line.trim()}`
    else after.push(line)
    gap = false
  }
  if (!items.length) return null
  return {
    after: after.join("\n"),
    steps: items.map((text) => {
      const [first, ...rest] = sentences(text)
      const at = dash(first)
      if (at < 0) return { lead: first, detail: rest }
      return { lead: first.slice(0, at).trim(), detail: [cap(first.slice(at + 3).trim()), ...rest] }
    }),
  }
}

/** Where a sentence turns to its explanation. Never inside code or brackets. */
function dash(text: string): number {
  let depth = 0
  let code = false
  for (let i = 0; i < text.length; i++) {
    const c = text[i]
    if (c === "`") code = !code
    else if (c === "(") depth++
    else if (c === ")") depth--
    else if (!code && depth <= 0 && text.startsWith(" — ", i)) return i
  }
  return -1
}

const SEVERITY = ["", "critical", "high", "medium", "low"]

/** Severity codes in words: "SEV2 (high severity)" and "severity SEV2" both
 *  become "high severity". The first word of a line or sentence is capital. */
export function severityWords(text: string): string {
  return text
    .replace(/(?:\bseverity[\s:=]+)?\bSEV-?([1-4])\b(?:\s*\((?:critical|high|medium|low)(?: severity)?\))?/gi, (_, n) => `${SEVERITY[Number(n)]} severity`)
    .replace(/(^|\n|[.!?]\s+)(critical|high|medium|low)(?= severity)/g, (_, before, word) => before + word[0].toUpperCase() + word.slice(1))
}
