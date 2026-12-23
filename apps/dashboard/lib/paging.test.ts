import assert from "node:assert/strict"
import { test } from "node:test"

import { pageNumbers, pageOf } from "./paging.ts"

const rows = Array.from({ length: 43 }, (_, i) => i)

test("a list is shown ten rows at a time, and the last page holds the rest", () => {
  assert.deepEqual(pageOf(rows, 1).rows, rows.slice(0, 10))
  const last = pageOf(rows, 5)
  assert.deepEqual([last.rows.length, last.first, last.last, last.total, last.pages], [3, 41, 43, 43, 5])
})

test("a page past the end is the last one, and an empty list has one empty page", () => {
  assert.equal(pageOf(rows, 99).page, 5)
  assert.equal(pageOf(rows, 0).page, 1)
  assert.deepEqual([pageOf([], 3).page, pageOf([], 3).pages, pageOf([], 3).first], [1, 1, 0])
})

test("page numbers keep the ends and the neighbours, and never hide just one", () => {
  assert.deepEqual(pageNumbers(1, 5), [1, 2, 0, 5])
  assert.deepEqual(pageNumbers(3, 5), [1, 2, 3, 4, 5])
  assert.deepEqual(pageNumbers(4, 9), [1, 2, 3, 4, 5, 0, 9])
  assert.deepEqual(pageNumbers(1, 1), [1])
})
