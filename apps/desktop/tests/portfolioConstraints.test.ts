import assert from "node:assert/strict"
import { it } from "node:test"

import { FAILURE_LABELS, constraintFailure } from "../src/lib/portfolioConstraints.ts"

it("recognizes structured constraint and optimizer failures", () => {
  const violation = {
    code: "PORTFOLIO_CONSTRAINT_VIOLATION",
    stage: "target",
    checks: { checks: [], truncated: false, omitted_passing_checks: 0, omitted_by_constraint: [] },
  }
  assert.equal(constraintFailure(violation), violation)
  assert.equal(constraintFailure({ code: "CONSTRAINTS_INFEASIBLE", suggestions: [] })?.code, "CONSTRAINTS_INFEASIBLE")
  assert.equal(constraintFailure({ code: "CONSTRAINT_DATA_STALE" })?.code, "CONSTRAINT_DATA_STALE")
})

it("leaves other errors to the ordinary error message", () => {
  for (const value of [null, undefined, "PORTFOLIO_CONSTRAINT_VIOLATION", {}, { code: "STRATEGY_EXECUTION_FAILED" }, { code: 42 }]) {
    assert.equal(constraintFailure(value), null)
  }
})

it("labels every failure code it recognizes", () => {
  for (const [code, label] of Object.entries(FAILURE_LABELS)) {
    assert.ok(label.length > 0, code)
  }
})
