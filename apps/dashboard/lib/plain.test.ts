import assert from "node:assert/strict"
import { test } from "node:test"

import { oneLine, reportParts, sentences, severityWords, stepsOf, symptom } from "./plain.ts"

const inc = (over = {}) => ({ title: "[checkout-service] CheckoutHighErrorRate", status: "resolved" as const, summary: "## TL;DR\nrevision 24 has `ERROR_RATE=0.6`", ...over })
const outcome = (action_type: string, status: string, verdict?: string) => ({ live_results: [{ action_type, target: "checkout-service", status }], verification: verdict ? { status: verdict } : null })

test("a list line is plain and never quotes the report", () => {
  assert.equal(oneLine(inc({ outcome: outcome("rollback", "EXECUTED", "RESOLVED") })), "Checkout was returning too many errors. The agent put back an earlier release of checkout, and it recovered.")
  assert.equal(oneLine(inc({ outcome: outcome("escalate", "EXECUTED") })), "Checkout was returning too many errors. The agent changed nothing and asked a person to step in.")
  assert.match(oneLine(inc({ outcome: { ...outcome("escalate", "EXECUTED"), pull_request: true } })), /The agent opened a pull request with a tested code fix\.$/)
  assert.match(oneLine(inc({ outcome: outcome("rollback", "EXECUTED") })), /recovery was not confirmed\.$/)
  assert.match(oneLine(inc({ outcome: outcome("rollback", "REFUSED") })), /The agent changed nothing\.$/)
})

test("a list line does not guess at what it was not told", () => {
  // A server that sends no outcome is not a record of no fix.
  assert.equal(oneLine(inc()), "Checkout was returning too many errors.")
  assert.match(oneLine(inc({ outcome: null })), /No fix is on record\.$/)
  assert.match(oneLine(inc({ summary: null })), /left no report\.$/)
  assert.match(oneLine(inc({ summary: "Investigation stopped by the spend rails: x" })), /stopped before it finished\.$/)
  assert.equal(symptom("[cart] SomethingOdd", true), null)
  assert.equal(symptom("Checkout looks wrong", true), null)
})

test("an open incident is described in the present", () => {
  assert.equal(oneLine(inc({ status: "investigating", summary: null })), "Checkout is returning too many errors. The agent is looking into it.")
})

test("sentences are not cut inside code, brackets or numbers", () => {
  assert.deepEqual(sentences("It rose to 0.59 (see a. B) at `x. Y`. checkout-service was slow, e.g. Tuesday. Done."), [
    "It rose to 0.59 (see a. B) at `x. Y`.", "checkout-service was slow, e.g. Tuesday.", "Done.",
  ])
})

test("a report is split at its headings, and any other text is left alone", () => {
  const r = reportParts("## TL;DR\nBad deploy.\n\n## What we saw\nOne. Two.\n\n## Next steps to resolve\n1. **Roll back**\n2. Verify")
  assert.equal(r?.short, "Bad deploy.")
  assert.deepEqual(r?.parts.map((p) => [p.heading, p.points.length]), [["What it saw", 2], ["What it recommended", 0]])
  assert.equal(reportParts("Investigation stopped by the spend rails"), null)
  assert.equal(reportParts("Intro\n## TL;DR\nx\n## Y\nz"), null)
})

test("a numbered list splits into what to do and why", () => {
  assert.deepEqual(stepsOf("1. **Roll back** now — it is the runbook's fix. Do not scale.\n2. Check `a — b`"), {
    after: "",
    steps: [{ lead: "**Roll back** now", detail: ["It is the runbook's fix.", "Do not scale."] }, { lead: "Check `a — b`", detail: [] }],
  })
  assert.equal(stepsOf("no list here"), null)
  assert.equal(stepsOf("1. one\n   - nested"), null)
})

test("severity codes read as words, and other text is left alone", () => {
  assert.equal(severityWords("SEV2 (high severity)"), "High severity")
  assert.equal(severityWords("Graded as severity SEV1. SEV3 before that."), "Graded as critical severity. Medium severity before that.")
  assert.equal(severityWords("SEV2: approved plan executed live"), "High severity: approved plan executed live")
  assert.equal(severityWords("Rolled back SEVERAL pods, several times"), "Rolled back SEVERAL pods, several times")
})
