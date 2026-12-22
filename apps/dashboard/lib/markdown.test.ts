import assert from "node:assert/strict"
import { test } from "node:test"

import { opening, parseInline, parseMarkdown, plainText } from "./markdown.ts"

test("headings, lists, code and tables are told apart", () => {
  const kinds = parseMarkdown("# Title\n\ntext\nmore\n\n- one\n- two\n\n```\nkubectl get pods\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |").map((b) => b.t)
  assert.deepEqual(kinds, ["h", "p", "list", "pre", "table"])
})

test("a nested list stays inside its item", () => {
  const [list] = parseMarkdown("1. first\n   - detail\n2. second")
  assert.ok(list.t === "list" && list.ordered && list.items.length === 2)
  assert.equal(list.items[0].children[0]?.t, "list")
})

test("only http links become links", () => {
  assert.equal(parseInline("[x](https://example.com)")[0].t, "link")
  assert.ok(parseInline("[x](javascript:alert(1))").every((i) => i.t !== "link"))
})

test("an unclosed code fence loses nothing", () => {
  assert.deepEqual(parseMarkdown("```\na\nb"), [{ t: "pre", text: "a\nb" }])
})

test("a star inside a name is not emphasis", () => {
  assert.deepEqual(parseInline("2*3*4"), [{ t: "text", text: "2*3*4" }])
})

test("a preview is plain text and ends at a sentence", () => {
  assert.equal(plainText("## Cause\n\n**Bad** deploy of `v2`."), "Bad deploy of v2.")
  assert.equal(opening(`The first sentence is long enough to stand. Then ${"word ".repeat(60)}`), "The first sentence is long enough to stand.")
})
