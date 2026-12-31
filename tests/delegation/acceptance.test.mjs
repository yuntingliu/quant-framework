import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { test } from 'node:test'
import { acceptResult } from '../../integrations/conexus/delegation/acceptance.mjs'

const MARKER = 'SECRET_REFERENCE'
const sha = bytes => createHash('sha256').update(bytes).digest('hex')

function fixtures() {
  const source = Buffer.from('frozen source')
  const data = Buffer.from('{"rows":2}')
  const evidence = Buffer.from('checked evidence')
  const output = Buffer.from('{"answer":2}')
  const request = {
    kind: 'delegation_request',
    version: '1.0',
    root_run_id: 'root-1',
    parent_task_id: 'parent-1',
    child_task_id: 'child-1',
    attempt_id: 'attempt-1',
    role: 'analyst',
    requirements: ['Return a row count.'],
    inputs: { sample: 'frozen' },
    source_refs: [{ id: 'source-1', sha256: sha(source) }],
    data_refs: [{ id: 'data-1', sha256: sha(data) }],
    output_schema_id: 'count.v1',
    completion_criteria: ['Return the exact count.'],
    permissions: { tools: [], write_scopes: [], allow_execution: false },
    budget: { timeout_ms: 1000, max_tokens: 100, max_cost_micros: 1000 },
  }
  const result = {
    kind: 'delegation_result',
    version: '1.0',
    root_run_id: 'root-1',
    parent_task_id: 'parent-1',
    child_task_id: 'child-1',
    attempt_id: 'attempt-1',
    status: 'completed',
    result: { rows: 2 },
    evidence_refs: [{ id: 'evidence-1', sha256: sha(evidence) }],
    output_refs: [{ id: 'output-1', sha256: sha(output) }],
  }
  const bytes = new Map([
    ['source-1', source], ['data-1', data], ['evidence-1', evidence], ['output-1', output],
  ])
  return { request, result, bytes }
}

function options(overrides = {}) {
  const { request, result, bytes } = fixtures()
  return {
    request,
    result,
    resolveRef: async ref => bytes.get(ref.id),
    validateOutput: async () => true,
    saveReceipt: async () => true,
    ...overrides,
  }
}

function rejectsCode(fn, code) {
  return assert.rejects(fn, error => {
    assert.equal(error.code, code)
    assert.ok(!error.message.includes(MARKER))
    return true
  })
}

test('accepts completed result only after verifying every pinned reference and saving bound receipt', async () => {
  const { request, result, bytes } = fixtures()
  const verifiedKinds = []
  let receipt
  const accepted = await acceptResult(options({
    request,
    result,
    resolveRef: async (ref, kind, boundRequest) => {
      assert.deepEqual(boundRequest, request)
      verifiedKinds.push(kind)
      return bytes.get(ref.id)
    },
    validateOutput: async (boundRequest, boundResult, verified) => {
      assert.deepEqual(boundRequest, request)
      assert.deepEqual(boundResult, result)
      assert.deepEqual(verified.map(item => item.kind), ['source', 'data', 'evidence', 'output'])
      assert.equal(verified[0].bytes.toString(), 'frozen source')
      return true
    },
    saveReceipt: async value => { receipt = value; return true },
  }))
  assert.equal(accepted.status, 'accepted')
  assert.equal(accepted.result_sha256, sha(Buffer.from(JSON.stringify(result))))
  assert.equal(receipt.identity.child_task_id, 'child-1')
  assert.deepEqual(verifiedKinds, ['source', 'data', 'evidence', 'output'])
})

test('rejects invalid schemas, identity mismatch, non-completed results and unknown fields', async () => {
  const bad = [
    { request: { kind: 'delegation_request' } },
    { result: { kind: 'delegation_result' } },
  ]
  for (const override of bad) {
    await rejectsCode(() => acceptResult(options(override)), override.request ? 'INVALID_REQUEST' : 'INVALID_RESULT')
  }
  const { result } = fixtures()
  const { result: _omitted, ...withoutResult } = result
  await rejectsCode(() => acceptResult(options({ result: withoutResult })), 'INVALID_RESULT')
  await rejectsCode(() => acceptResult(options({ result: { ...result, child_task_id: 'other' } })), 'IDENTITY_MISMATCH')
  await rejectsCode(() => acceptResult(options({ result: { ...withoutResult, status: 'failed', reason: 'no' } })), 'STATUS_NOT_COMPLETED')
  await rejectsCode(() => acceptResult(options({ request: { ...fixtures().request, extra: true } })), 'INVALID_REQUEST')
})

test('rejects unresolved, non-buffer and digest-mismatched references', async () => {
  await rejectsCode(() => acceptResult(options({ resolveRef: async () => undefined })), 'REFERENCE_UNRESOLVED')
  await rejectsCode(() => acceptResult(options({ resolveRef: async () => 'not a buffer' })), 'REFERENCE_UNRESOLVED')
  await rejectsCode(() => acceptResult(options({
    resolveRef: async ref => ref.id === MARKER ? undefined : Buffer.from('wrong'),
  })), 'REFERENCE_DIGEST_MISMATCH')
})

test('requires output validation to be exactly true and receipt persistence to explicitly succeed', async () => {
  for (const value of [false, undefined, 1, 'true']) {
    await rejectsCode(() => acceptResult(options({ validateOutput: async () => value })), 'OUTPUT_INVALID')
  }
  for (const value of [false, undefined, { ok: true }]) {
    await rejectsCode(() => acceptResult(options({ saveReceipt: async () => value })), 'RECEIPT_REJECTED')
  }
  await rejectsCode(() => acceptResult(options({
    validateOutput: async () => { throw new Error(MARKER) },
  })), 'OUTPUT_INVALID')
  await rejectsCode(() => acceptResult(options({
    saveReceipt: async () => { throw new Error(MARKER) },
  })), 'RECEIPT_REJECTED')
})

test('cancellation before or during asynchronous boundaries never accepts', async () => {
  const controller = new AbortController()
  controller.abort()
  await rejectsCode(() => acceptResult(options({ signal: controller.signal })), 'CANCELLED')
  const during = new AbortController()
  await rejectsCode(() => acceptResult(options({
    signal: during.signal,
    resolveRef: async ref => { during.abort(); return fixtures().bytes.get(ref.id) },
  })), 'CANCELLED')
})

test('a successful saveReceipt is accepted even if cancelled during the save', async () => {
  const controller = new AbortController()
  let saved
  const accepted = await acceptResult(options({
    signal: controller.signal,
    saveReceipt: async receipt => {
      saved = receipt
      controller.abort()
      return true
    },
  }))
  assert.equal(accepted.status, 'accepted')
  assert.deepEqual(saved, accepted)
})
