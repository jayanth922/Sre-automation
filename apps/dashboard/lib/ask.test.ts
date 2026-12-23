import assert from "node:assert/strict"
import { test } from "node:test"

import { answerSentence, periodText, readings } from "./ask.ts"
import type { NLQueryResult } from "./console.ts"

const ans = (over: Partial<NLQueryResult>, ...rows: [string | null, string][]): NLQueryResult => ({
  question: "q", promql: "x", valid: true, executed: true, error: null, window: "1h", ...over,
  data: rows.map(([name, value]) => ({ metric: name ? { service: name } : {}, value: [0, value] })),
})

test("an answer names what it read, for whom and over which period", () => {
  assert.equal(answerSentence(ans({ kind: "latency", quantile: 0.95, service: "checkout-service" }, [null, "49.07"])),
    "95% of checkout-service requests finished within 49 ms over the last hour.")
  assert.equal(answerSentence(ans({ kind: "error_rate", window: "30m" }, [null, "0.0092"])),
    "Under 0.01% of all requests in the cluster failed over the last 30 minutes.")
  assert.equal(answerSentence(ans({ kind: "error_rate", service: "cart" }, [null, "0"])), "None of the cart requests failed over the last hour.")
  assert.equal(answerSentence(ans({ kind: "error_count" }, [null, "3.004"])), "3 requests failed in the whole cluster over the last hour.")
  assert.equal(answerSentence(ans({ kind: "cpu", window: null }, [null, "1.09"])), "CPU in use across the cluster is 1.09%.")
})

test("a by-service answer leads with the highest, and zeros are not a winner", () => {
  const a = ans({ kind: "latency", quantile: 0.95, by_service: true }, ["pay", "9.5"], ["gw", "49.3"])
  assert.deepEqual(readings(a).map((r) => r.name), ["gw", "pay"])
  assert.match(answerSentence(a) ?? "", /^gw is slowest: 95% of its requests finished within 49 ms/)
  assert.equal(answerSentence(ans({ kind: "error_rate", by_service: true }, ["pay", "0"], ["gw", "0"])), "No service failed a request over the last hour.")
})

test("services that read the same share first place, and fastest means the lowest", () => {
  const rows: [string, string][] = [["gw", "49.3"], ["checkout", "49.04"], ["pay", "9.5"]]
  const a = { kind: "latency", quantile: 0.95, by_service: true } as const
  assert.match(answerSentence(ans(a, ...rows)) ?? "", /^gw and checkout are slowest: 95% of their requests/)
  assert.match(answerSentence(ans({ ...a, question: "which service is fastest" }, ...rows)) ?? "", /^pay is fastest: .* 10 ms/)
  assert.match(answerSentence(ans(a, ["gw", "49.3"], ["checkout", "49.04"])) ?? "", /^All 2 services read the same: 49 ms/)
})

test("no reading is not an answer", () => {
  assert.equal(answerSentence(ans({ kind: "latency" }, [null, "NaN"])), null)
  assert.equal(periodText("24h"), "the last 24 hours")
})
