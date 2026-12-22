import assert from "node:assert/strict"
import { test } from "node:test"

import { type AlertRule, daily, niceTop, openSpans, timeTicks, watching } from "./chart.ts"
import { trendLines } from "./console.ts"

test("a tiny reading stays tiny on the scale", () => {
  assert.equal(niceTop(0.07, 1), 1)
  const [y] = trendLines([0.07], 10, 100, niceTop(0.07, 1)).lines[0].split(" ")[0].split(",").slice(1).map(Number)
  assert.ok(y > 90, `drawn at ${y} of 100, which is near the top`)
})

test("the scale is round and holds the peak", () => {
  assert.equal(niceTop(42, 1), 50)
  assert.equal(niceTop(2.6, 0), 5)
  assert.equal(niceTop(100, 1), 100)
  assert.equal(niceTop(null, 0), 1)
})

test("time ticks are few and inside the window", () => {
  for (const hours of [1, 6, 24, 72]) {
    const t = timeTicks(1_800_000_000, 1_800_000_000 + hours * 3600)
    assert.ok(t.length >= 3 && t.length <= 7, `${hours}h gave ${t.length}`)
    assert.ok(t.every((x) => x >= 1_800_000_000 && x <= 1_800_000_000 + hours * 3600))
  }
})

test("an incident is marked only while it was open, and an open one runs to now", () => {
  const at = (s: number) => new Date(s * 1000).toISOString()
  const spans = openSpans([
    { id: "before", created_at: at(10), resolved_at: at(50) },
    { id: "across", created_at: at(80), resolved_at: at(120) },
    { id: "open", created_at: at(150), resolved_at: null },
  ], 100, 200)
  assert.deepEqual(spans, [{ id: "across", from: 100, to: 120 }, { id: "open", from: 150, to: 200 }])
})

test("each incident counts on its own UTC day, quiet days included", () => {
  const now = Date.parse("2026-12-22T10:00:00Z")
  const d = daily(["2026-12-22T00:01:00Z", "2026-12-20T23:59:00Z", "2026-11-01T00:00:00Z"], 3, now)
  assert.deepEqual(d.map((x) => x.count), [1, 0, 1])
})

test("a general rule never counts as a service's own alert", () => {
  const rule = (name: string, service: string | null): AlertRule => ({ name, service, severity: null, state: "inactive", for_seconds: 0, query: "" })
  const { own, general } = watching([rule("A", "cart"), rule("B", null), rule("C", "cart-cache")], "cart")
  assert.deepEqual([own.map((r) => r.name), general.map((r) => r.name)], [["A"], ["B"]])
})
