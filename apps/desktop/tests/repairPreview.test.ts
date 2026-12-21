import assert from "node:assert/strict"
import test from "node:test"
import { repairUrl, selection, repairError } from "../src/widgets/data/repairPreview.ts"

const batch = { steps: 2, targets: 4, start: "2024-01-02", end: "2024-01-04", symbols: 2, datasets: ["bars"] }
const small = { ...batch, digest: "abc", batches: [] }
const large = { ...small, steps: 102, targets: 204, batches: [{ ...batch, steps: 100, targets: 200 }, batch] }

test("small and empty plans remain distinct", () => {
  assert.equal(selection(small, null), small)
  assert.equal(selection({ ...small, steps: 0 }, null), null)
  assert.doesNotMatch(repairUrl("a", small, null), /batch_index/)
})

test("batch choice is mandatory and zero based", () => {
  for (const index of [null, -1, 2, 0.5]) {
    assert.equal(selection(large, index), null)
    assert.throws(() => repairUrl("a", large, index))
  }
  assert.equal(selection(large, 1)?.targets, 4)
  assert.match(repairUrl("a", large, 0), /batch_index=0/)
  assert.match(repairUrl("a", large, 1), /batch_index=1/)
  assert.match(repairUrl("a", large, 1), /plan_digest=abc/)
  assert.match(repairUrl("a", large, 1), /confirm_repair=true/)
})

test("invalid or stale plans require a fresh check", () => {
  for (const status of [409, 422, 404]) assert.match(repairError({ status }), /重新检查/)
})
