import assert from "node:assert/strict"
import { describe, it } from "node:test"
import { MAXIMUM, isFinished, pairOf, problem, toggle, type FundChoices } from "../src/lib/myFund.ts"

const limits: FundChoices = { strategies: [], start: "2022-01-04", end: "2026-07-10" }

describe("build your own fund", () => {
  it("adds, removes and stops at a full fund", () => {
    assert.deepEqual(toggle(["a"], "b"), ["a", "b"])
    assert.deepEqual(toggle(["a", "b"], "a"), ["b"])
    const full = Array.from({ length: MAXIMUM }, (_, i) => String(i))
    assert.equal(toggle(full, "one more"), full)
    assert.equal(toggle(full, "0").length, MAXIMUM - 1)
  })
  it("says what is missing before a run", () => {
    assert.equal(problem(["a"], limits.start, limits.end, limits), "too_few")
    assert.equal(problem(["a", "b"], "2021-12-31", limits.end, limits), "dates")
    assert.equal(problem(["a", "b"], "2024-01-01", "2023-01-01", limits), "dates")
    assert.equal(problem(["a", "b"], "", limits.end, limits), "dates")
    assert.equal(problem(["a", "b"], limits.start, limits.end, limits), null)
  })
  it("finds a pair in either order and knows when to stop asking", () => {
    const pairs = [{ first: "a", second: "b", correlation: 0.8, common_holdings: 0.4 }]
    assert.equal(pairOf(pairs, "b", "a"), pairs[0])
    assert.equal(pairOf(pairs, "a", "c"), undefined)
    const run = { id: "x", done: 0, total: 2, error: null, result: null }
    assert.equal(isFinished({ ...run, status: "running" }), false)
    assert.equal(isFinished({ ...run, status: "failed" }), true)
    assert.equal(isFinished(null), false)
  })
})
