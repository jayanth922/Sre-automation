import assert from "node:assert/strict"
import { test } from "node:test"

import { endings, repeats } from "./patterns.ts"

const outcome = (verdict: string | null, ...actions: string[]) => ({
  live_results: actions.map((action_type) => ({ action_type, target: "checkout", status: "EXECUTED" })),
  verification: verdict ? { status: verdict } : null,
})
let n = 0
const inc = (o: ReturnType<typeof outcome> | null | undefined, over = {}) => ({
  id: String(++n), title: "[checkout] HighErrorRate", status: "resolved" as const, outcome: o,
  created_at: `2026-12-${String(n).padStart(2, "0")}T00:00:00Z`, ...over,
})

test("a resolved incident is only the agent's fix when recovery was confirmed", () => {
  const rows = [
    inc(outcome("RESOLVED", "inspect", "rollback")),
    inc(outcome("FAILED", "restart")),
    inc(outcome(null, "escalate")),
    inc(null),
    inc(null, { status: "investigating" }),
  ]
  assert.deepEqual(endings(rows)?.map((e) => [e.ending, e.count]), [["fixed", 1], ["unconfirmed", 1], ["person", 1], ["unchanged", 1], ["open", 1]])
  // A server that sends no outcomes is not a record of no fixes.
  assert.equal(endings([inc(undefined)]), null)
})

test("a repeat alert lists each fix, how often it held, and the newest incident", () => {
  const rows = [
    inc(outcome("RESOLVED", "rollback")),
    inc(outcome("FAILED", "rollback")),
    inc(outcome("RESOLVED", "restart", "scale")),
    inc(null, { title: "[cart] Once" }),
  ]
  const [only, ...rest] = repeats(rows)
  assert.equal(rest.length, 0)
  assert.equal(only.count, 3)
  assert.equal(only.latest.id, rows[2].id)
  assert.deepEqual(only.fixes, [{ what: "Rolled back", times: 2, held: 1 }, { what: "Restarted and scaled", times: 1, held: 1 }])
})
