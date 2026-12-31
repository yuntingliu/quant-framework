import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createDelegationRegistry } from '../../integrations/conexus/delegation/registry.mjs'

const DIGEST = 'a'.repeat(64)

function context(overrides = {}) {
  return {
    rootRunId: 'run-root-1',
    parentTaskId: 'task-parent-1',
    parentStatus: 'running',
    requestKey: 'key-1',
    ...overrides,
  }
}

function request(overrides = {}) {
  return {
    kind: 'delegation_request',
    version: '1.0',
    root_run_id: 'run-root-1',
    parent_task_id: 'task-parent-1',
    child_task_id: 'task-child-1',
    attempt_id: 'attempt-1',
    role: 'readonly_statistician',
    requirements: ['Count rows in the frozen sample.'],
    inputs: { sample: { rows: 3 } },
    source_refs: [{ id: 'source-1', sha256: DIGEST }],
    data_refs: [],
    output_schema_id: 'delegation.statistics.v1',
    completion_criteria: ['Return the exact row count.'],
    permissions: { tools: [], write_scopes: [], allow_execution: false },
    budget: { timeout_ms: 1000, max_tokens: 0, max_cost_micros: 0 },
    ...overrides,
  }
}

function result() {
  return {
    kind: 'delegation_result',
    version: '1.0',
    root_run_id: 'run-root-1',
    parent_task_id: 'task-parent-1',
    child_task_id: 'task-child-1',
    attempt_id: 'attempt-1',
    status: 'completed',
    result: { row_count: 3 },
    evidence_refs: [{ id: 'evidence-1', sha256: DIGEST }],
    output_refs: [],
  }
}

function assertErrorCode(fn, code, forbidden = null) {
  assert.throws(fn, error => {
    assert.equal(error.code, code)
    assert.equal(typeof error.message, 'string')
    assert.ok(error.message.length > 0)
    if (forbidden !== null) {
      assert.ok(!error.message.includes(forbidden))
    }
    return true
  })
}

test('first registration dispatches an isolated snapshot', () => {
  const registry = createDelegationRegistry()
  const ctx = context()
  const req = request()
  const first = registry.register(ctx, req)
  assert.equal(first.dispatch, true)
  assert.deepEqual(first.request, req)

  req.inputs.sample.rows = 999
  req.requirements.push('Mutated after registration.')
  first.request.budget.timeout_ms = 42
  ctx.requestKey = 'mutated-context'

  const replay = registry.register(context(), request())
  assert.equal(replay.dispatch, false)
  assert.deepEqual(replay.request, request())
})

test('same key same request ignores nested object key order', () => {
  const registry = createDelegationRegistry()
  const ctx = context()
  const original = request()
  assert.equal(registry.register(ctx, original).dispatch, true)

  const reordered = {
    version: '1.0',
    kind: 'delegation_request',
    attempt_id: 'attempt-1',
    child_task_id: 'task-child-1',
    parent_task_id: 'task-parent-1',
    root_run_id: 'run-root-1',
    role: 'readonly_statistician',
    requirements: ['Count rows in the frozen sample.'],
    inputs: { sample: { rows: 3 } },
    source_refs: [{ sha256: DIGEST, id: 'source-1' }],
    data_refs: [],
    output_schema_id: 'delegation.statistics.v1',
    completion_criteria: ['Return the exact row count.'],
    permissions: { allow_execution: false, write_scopes: [], tools: [] },
    budget: { max_cost_micros: 0, max_tokens: 0, timeout_ms: 1000 },
  }
  const replay = registry.register(ctx, reordered)
  assert.equal(replay.dispatch, false)
  assert.deepEqual(replay.request, original)
})

test('same key different content conflicts, including array order', () => {
  const registry = createDelegationRegistry()
  const ctx = context()
  const original = request()
  assert.equal(registry.register(ctx, original).dispatch, true)

  assertErrorCode(
    () => registry.register(ctx, request({
      budget: { timeout_ms: 2000, max_tokens: 0, max_cost_micros: 0 },
    })),
    'DUPLICATE_CONFLICT',
  )
  assert.deepEqual(registry.register(ctx, request()), {
    dispatch: false,
    request: original,
  })

  const arrayCtx = context({ requestKey: 'key-array' })
  const ordered = request({
    child_task_id: 'task-child-2',
    attempt_id: 'attempt-2',
    requirements: ['First requirement.', 'Second requirement.'],
  })
  assert.equal(registry.register(arrayCtx, ordered).dispatch, true)
  assertErrorCode(
    () => registry.register(arrayCtx, request({
      child_task_id: 'task-child-2',
      attempt_id: 'attempt-2',
      requirements: ['Second requirement.', 'First requirement.'],
    })),
    'DUPLICATE_CONFLICT',
  )
})

test('invalid context fields are rejected before inspecting the request', () => {
  const registry = createDelegationRegistry()
  const invalidContexts = [
    null,
    undefined,
    'context',
    [],
    {},
    context({ rootRunId: '' }),
    context({ rootRunId: '   \t ' }),
    context({ rootRunId: 7 }),
    context({ parentTaskId: '' }),
    context({ parentTaskId: ' \n ' }),
    context({ parentStatus: '' }),
    context({ parentStatus: '   ' }),
    context({ requestKey: '' }),
    context({ requestKey: '  ' }),
  ]
  for (const ctx of invalidContexts) {
    assertErrorCode(() => registry.register(ctx, null), 'INVALID_CONTEXT')
  }
})

test('non-running parent status rejects registration and replay', () => {
  const registry = createDelegationRegistry()
  assert.equal(registry.register(context(), request()).dispatch, true)
  for (const status of ['completed', 'queued', 'blocked', ' failed']) {
    assertErrorCode(
      () => registry.register(context({ parentStatus: status }), request()),
      'PARENT_NOT_RUNNING',
    )
  }
})

test('invalid requests and results are rejected without polluting the registry', () => {
  const registry = createDelegationRegistry()
  const ctx = context()
  const invalidRequests = [
    null,
    undefined,
    'request',
    [],
    {},
    result(),
    request({ version: '2.0' }),
    request({ kind: 'delegation_result' }),
    request({ requirements: [] }),
    request({ source_refs: [], data_refs: [] }),
    request({ source_refs: [{ id: 'source-1', sha256: 'A'.repeat(64) }] }),
    request({ permissions: { tools: [], write_scopes: [], allow_execution: 'false' } }),
    request({ budget: { timeout_ms: 0, max_tokens: 0, max_cost_micros: 0 } }),
    request({ child_task_id: 'task-parent-1' }),
    request({ key: 'secret-key' }),
  ]
  for (const candidate of invalidRequests) {
    assertErrorCode(() => registry.register(ctx, candidate), 'INVALID_REQUEST')
  }
  assert.equal(registry.register(ctx, request()).dispatch, true)
})

test('request identity must match the trusted context', () => {
  const registry = createDelegationRegistry()
  assertErrorCode(
    () => registry.register(context(), request({ root_run_id: 'run-root-other' })),
    'PARENT_MISMATCH',
  )
  assertErrorCode(
    () => registry.register(context(), request({ parent_task_id: 'task-parent-other' })),
    'PARENT_MISMATCH',
  )
  assert.equal(registry.register(context(), request()).dispatch, true)
})

test('child task and attempt ids are unique per root across different keys', () => {
  const registry = createDelegationRegistry()
  assert.equal(registry.register(context({ requestKey: 'key-1' }), request()).dispatch, true)
  assertErrorCode(
    () => registry.register(context({ requestKey: 'key-2' }), request({ attempt_id: 'attempt-2' })),
    'DUPLICATE_CHILD_TASK',
  )
  assertErrorCode(
    () => registry.register(context({ requestKey: 'key-3' }), request({ child_task_id: 'task-child-2' })),
    'DUPLICATE_ATTEMPT',
  )
  assertErrorCode(
    () => registry.register(context({ parentTaskId: 'task-parent-2', requestKey: 'key-4' }), request({
      parent_task_id: 'task-parent-2',
      child_task_id: 'task-child-2',
    })),
    'DUPLICATE_ATTEMPT',
  )
  const otherRoot = registry.register(context({ rootRunId: 'run-root-2', requestKey: 'key-1' }), request({
    root_run_id: 'run-root-2',
  }))
  assert.equal(otherRoot.dispatch, true)
})

test('near-simultaneous replays dispatch only once', async () => {
  const registry = createDelegationRegistry()
  const ctx = context()
  const req = request()
  const outcomes = await Promise.all(
    Array.from({ length: 12 }, () => Promise.resolve().then(() => registry.register(ctx, request()))),
  )
  assert.equal(outcomes.filter(outcome => outcome.dispatch).length, 1)
  assert.equal(outcomes.filter(outcome => !outcome.dispatch).length, 11)
  for (const outcome of outcomes) {
    assert.deepEqual(outcome.request, req)
  }
})

test('separate registry instances do not share state', () => {
  const first = createDelegationRegistry()
  const second = createDelegationRegistry()
  const ctx = context()
  assert.equal(first.register(ctx, request()).dispatch, true)
  assert.equal(second.register(ctx, request()).dispatch, true)
  assert.equal(first.register(ctx, request()).dispatch, false)
  assert.equal(second.register(ctx, request()).dispatch, false)
})

test('rejections do not reserve ids and error messages never echo input', () => {
  const registry = createDelegationRegistry()
  const sentinel = 'SENTINEL_DO_NOT_ECHO_9f3c'
  const ctx = context({ rootRunId: sentinel })
  assertErrorCode(
    () => registry.register(ctx, request({ root_run_id: 'run-root-other', role: sentinel })),
    'PARENT_MISMATCH',
    sentinel,
  )
  assertErrorCode(
    () => registry.register(context(), request({
      budget: { timeout_ms: -1, max_tokens: 0, max_cost_micros: 0 },
      role: sentinel,
    })),
    'INVALID_REQUEST',
    sentinel,
  )
  assertErrorCode(
    () => registry.register(context(), request({ key: sentinel })),
    'INVALID_REQUEST',
    sentinel,
  )
  assert.equal(registry.register(context(), request()).dispatch, true)
  assertErrorCode(
    () => registry.register(context(), request({ role: sentinel })),
    'DUPLICATE_CONFLICT',
    sentinel,
  )
  assertErrorCode(
    () => registry.register(context({ parentStatus: 'completed' }), request({ role: sentinel })),
    'PARENT_NOT_RUNNING',
    sentinel,
  )
})

test('failed attempt allows a fresh attempt_id for the same child without bypassing guards', () => {
  const registry = createDelegationRegistry({ maxChildren: 1 })
  const ctx = context()
  const first = registry.register(ctx, request())
  assert.equal(first.dispatch, true)
  registry.settle(ctx, first.request, 'failed')

  assertErrorCode(() => registry.register(ctx, request()), 'DUPLICATE_ATTEMPT')
  assertErrorCode(
    () => registry.register(context({ requestKey: 'key-reused-attempt' }), request()),
    'DUPLICATE_ATTEMPT',
  )

  for (const retryContext of [ctx, context({ requestKey: 'changed' })]) {
    assertErrorCode(
      () => registry.register(retryContext, request({ attempt_id: 'attempt-2', requirements: ['Changed task'] })),
      'DUPLICATE_CONFLICT',
    )
  }

  const sameKey = registry.register(ctx, request({ attempt_id: 'attempt-2' }))
  assert.equal(sameKey.dispatch, true)
  assert.equal(sameKey.request.attempt_id, 'attempt-2')
  registry.settle(ctx, sameKey.request, 'failed')

  const newKey = registry.register(context({ requestKey: 'key-3' }), request({ attempt_id: 'attempt-3' }))
  assert.equal(newKey.dispatch, true)
  assert.equal(newKey.request.attempt_id, 'attempt-3')
  assertErrorCode(
    () => registry.register(context({ requestKey: 'key-4' }), request({
      child_task_id: 'task-child-2',
      attempt_id: 'attempt-4',
    })),
    'CHILD_LIMIT',
  )

  registry.settle(context({ requestKey: 'key-3' }), newKey.request, 'accepted')
  assertErrorCode(
    () => registry.register(context({ requestKey: 'key-5' }), request({ attempt_id: 'attempt-5' })),
    'DUPLICATE_CHILD_TASK',
  )
  assert.deepEqual(registry.register(context({ requestKey: 'key-3' }), newKey.request), {
    dispatch: false,
    request: newKey.request,
  })
})

test('concurrent retries with new attempt ids dispatch only one active attempt per child', async () => {
  const registry = createDelegationRegistry()
  const ctx = context()
  const first = registry.register(ctx, request())
  assert.equal(first.dispatch, true)
  registry.settle(ctx, first.request, 'failed')

  const outcomes = await Promise.all(
    Array.from({ length: 8 }, (_, index) => Promise.resolve().then(() => {
      try {
        return registry.register(
          context({ requestKey: `retry-${index}` }),
          request({ attempt_id: `attempt-${index + 2}` }),
        )
      } catch (error) {
        return { error }
      }
    })),
  )
  assert.equal(outcomes.filter(outcome => outcome.dispatch === true).length, 1)
  assert.equal(outcomes.filter(outcome => outcome.error?.code === 'DUPLICATE_CHILD_TASK').length, 7)
})
