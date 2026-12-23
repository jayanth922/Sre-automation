import assert from "node:assert/strict"
import { test } from "node:test"

import { answered, asked, auditCheck, checksFrom, readLiteral, whyNot } from "./evidence.ts"

const cut = (text: string) => ({ text, omitted_chars: 0 })
const call = (name: string, args: object, id?: string) => ({ name, id, arguments: cut(JSON.stringify(args)) })
const ask = (...tool_calls: object[]) => ({ role: "ai", content: cut(""), tool_calls })
const reply = (tool_name: string, body: object | string, over = {}) => ({ role: "tool", tool_name, content: cut(typeof body === "string" ? body : JSON.stringify(body)), tool_calls: [], ...over })
const read = (messages: object[], tool_failures: object[] = [], log: object[] = []) => checksFrom({ messages, tool_failures } as never, log as never)
const metric = (v: string) => ({ result: [{ metric: {}, value: [0, v] }] })

test("both JSON and Python text are read, and a cut-off one says so", () => {
  assert.deepEqual(readLiteral(`{'a': None, 'b': [True, "it's"]}`), { value: { a: null, b: [true, "it's"] }, complete: true })
  const half = readLiteral('{"a": 1, "b": "tw')
  assert.equal(half.complete, false)
  assert.equal((half.value as { a: number }).a, 1)
})

test("answers given together are tied to their question by call id", () => {
  const got = read([
    ask(call("get_metric", { query: "a_up" }, "1"), call("get_metric", { query: "b_up" }, "2")),
    reply("get_metric", metric("2"), { tool_call_id: "2" }),
    reply("get_metric", metric("1"), { tool_call_id: "1" }),
  ])
  assert.deepEqual(got.map((c) => [c.query, c.answer]), [["a_up", ["1"]], ["b_up", ["2"]]])
})

test("an answer that could belong to either question is tied to neither", () => {
  const got = read([ask(call("get_metric", { query: "a_up" }), call("get_metric", { query: "b_up" })), reply("get_metric", metric("2"))])
  assert.equal(got.length, 3)
  assert.deepEqual(got.slice(0, 2).map((c) => c.state), ["unknown", "unknown"])
  assert.match(got[2].asked, /was not recorded/)
})

test("a call that was refused is not a call that failed", () => {
  const error = "requested window is 1 day, 0:00:00; maximum incident window is 3:00:00"
  const one = (kind: string) => read([ask(call("list_commits", {})), reply("list_commits", "Error", { tool_status: "error" })], [{ tool: "list_commits", kind, error }])[0]
  assert.equal(one("call_not_run").state, "refused")
  assert.equal(one("tool_error").state, "failed")
  assert.equal(whyNot(error), "It asked for a longer stretch of time than it is allowed (3 hours at most).")
})

test("no data is not a zero", () => {
  assert.equal(answered("get_metric", '{"result": []}').state, "empty")
  assert.deepEqual(answered("get_metric", JSON.stringify(metric("0"))), { state: "ok", points: ["0"] })
  // Cut off before the rows: nothing can be said.
  assert.equal(answered("get_metric", '{"result": [').state, "unknown")
})

test("a query is named by what it measures", () => {
  const sum = (m: string) => `sum(rate(${m}{service="shop"}[5m]))`
  assert.equal(asked("get_metric", { query: `${sum("http_errors_total")} / ${sum("http_requests_total")}` }), "Share of HTTP requests that failed for shop")
  assert.equal(asked("query_logs", { query: '{app="shop"} |~ "(?i)(fatal|panic)"' }), "Log lines from shop containing `fatal|panic`")
})

test("series are read as a movement, named without label jargon", () => {
  const body = { result: [{ metric: { reason: "card_declined" }, values: [[0, "0"], [1, "0.5"], [2, "0.3"]] }] }
  assert.deepEqual(answered("get_metric_range", JSON.stringify(body)).points, ["Card declined: went from 0 to 0.3, highest 0.5"])
})

test("a log row of prose is not a call", () => {
  assert.equal(auditCheck({ id: "1", tool_name: "note", tool_args: "some prose" }), null)
  assert.equal(auditCheck({ id: "1", tool_name: "get_metric", tool_args: '{"query":"a_up"}', status: "REFUSED", error_message: "no" })?.state, "refused")
})

test("golden signals are read in words, and an unmeasured one keeps its own", () => {
  const summary = "latency_p99_seconds=0.0099; traffic_rps=4.158; saturation MEASURED: cpu_cores=0.008339 of limit 0.5, memory_bytes=5.669e+07 of limit 2.684e+08; saturation NOT MEASURED; scrape_up=1"
  assert.deepEqual(answered("get_golden_signals", JSON.stringify({ summary })).points, [
    "99 in 100 requests took 0.0099 seconds or less",
    "4.16 requests a second",
    "Using 0.00834 of 0.5 CPU cores and 56.7 MB of 268 MB memory",
    "saturation NOT MEASURED",
    "Its metrics were being collected",
  ])
  assert.deepEqual(answered("get_golden_signals", JSON.stringify({ summary: "errors_rps=0.8022; saturation_ratio=0.2" })).points, [
    "0.802 failed requests a second",
    "Using 20% of its capacity",
  ])
})
