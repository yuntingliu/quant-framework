import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createDelegationRegistry } from '../../integrations/conexus/delegation/registry.mjs'

const DIGEST = 'a'.repeat(64)

function context(overrides = {}) {
  return {
    rootRunId: 'run-root-1',
    parentTaskId: 'root-task-1',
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
    parent_task_id: 'root-task-1',
    child_task_id: 'child-task-1',
    attempt_id: 'attempt-1',
    role: 'readonly_statistician',
    requirements: ['Count rows.'],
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

function assertErrorCode(fn, code) {
  assert.throws(fn, error => {
    assert.equal(error.code, code)
    assert.equal(typeof error.message, 'string')
    assert.ok(error.message.length > 0)
    return true
  })
}

function register(
  registry,
  { rootRunId = 'run-root-1', parentTaskId = 'root-task-1', requestKey = 'key-1' } = {},
  reqOverrides = {},
) {
  return registry.register(
    context({ rootRunId, parentTaskId, requestKey }),
    request({ root_run_id: rootRunId, parent_task_id: parentTaskId, ...reqOverrides }),
  )
}

test('invalid limit configuration throws INVALID_LIMIT', () => {
  const invalidOptions = [
    { maxDepth: -1 },
    { maxChildren: -1 },
    { maxDepth: 1.5 },
    { maxChildren: 0.5 },
    { maxDepth: '1' },
    { maxChildren: null },
    { maxDepth: NaN },
    { maxChildren: Infinity },
    { maxDepth: Number.MAX_SAFE_INTEGER + 1 },
    { maxChildren: -Number.MAX_SAFE_INTEGER },
    null,
    [],
    'limits',
  ]
  for (const options of invalidOptions) {
    assertErrorCode(() => createDelegationRegistry(options), 'INVALID_LIMIT')
  }
})

test('default limits bind the root task and allow only depth one', () => {
  const registry = createDelegationRegistry()
  const first = register(registry, { requestKey: 'key-1' }, { child_task_id: 'child-1', attempt_id: 'attempt-1' })
  assert.equal(first.dispatch, true)
  assert.deepEqual(first.request, request({ child_task_id: 'child-1', attempt_id: 'attempt-1' }))

  assertErrorCode(
    () => register(registry, { parentTaskId: 'child-1', requestKey: 'key-2' }, {
      child_task_id: 'grandchild-1',
      attempt_id: 'attempt-2',
    }),
    'DEPTH_EXCEEDED',
  )
  assert.equal(
    register(registry, { requestKey: 'key-3' }, { child_task_id: 'child-2', attempt_id: 'attempt-3' }).dispatch,
    true,
  )
})

test('configured deeper maxDepth allows legal multi-level chains', () => {
  const registry = createDelegationRegistry({ maxDepth: 3 })
  assert.equal(register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch, true)
  assert.equal(
    register(registry, { parentTaskId: 'c1', requestKey: 'k2' }, { child_task_id: 'c2', attempt_id: 'a2' }).dispatch,
    true,
  )
  assert.equal(
    register(registry, { parentTaskId: 'c2', requestKey: 'k3' }, { child_task_id: 'c3', attempt_id: 'a3' }).dispatch,
    true,
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c3', requestKey: 'k4' }, { child_task_id: 'c4', attempt_id: 'a4' }),
    'DEPTH_EXCEEDED',
  )
})

test('unknown parent, loop to root, and foreign-root parent are rejected', () => {
  const registry = createDelegationRegistry({ maxDepth: 3 })
  assert.equal(register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch, true)
  assertErrorCode(
    () => register(registry, { parentTaskId: 'unknown-task', requestKey: 'k2' }, {
      child_task_id: 'c2',
      attempt_id: 'a2',
    }),
    'INVALID_PARENT_TASK',
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c1', requestKey: 'k3' }, {
      child_task_id: 'root-task-1',
      attempt_id: 'a3',
    }),
    'INVALID_REQUEST',
  )
  assert.equal(
    register(registry, { rootRunId: 'run-root-2', parentTaskId: 'root-task-2', requestKey: 'k1' }, {
      child_task_id: 'c1',
      attempt_id: 'a1',
    }).dispatch,
    true,
  )
  assertErrorCode(
    () => register(registry, { rootRunId: 'run-root-2', parentTaskId: 'root-task-1', requestKey: 'k4' }, {
      child_task_id: 'c2-root-b',
      attempt_id: 'a4',
    }),
    'INVALID_PARENT_TASK',
  )
})

test('zero depth or zero child capacity forbids new registrations', () => {
  const zeroDepth = createDelegationRegistry({ maxDepth: 0 })
  assertErrorCode(() => register(zeroDepth), 'DEPTH_EXCEEDED')
  const zeroChildren = createDelegationRegistry({ maxChildren: 0 })
  assertErrorCode(() => register(zeroChildren), 'CHILD_LIMIT')
})

test('maxChildren counts descendants per root and roots have independent caps', () => {
  const registry = createDelegationRegistry({ maxDepth: 3, maxChildren: 2 })
  assert.equal(register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch, true)
  assert.equal(
    register(registry, { parentTaskId: 'c1', requestKey: 'k2' }, { child_task_id: 'c2', attempt_id: 'a2' }).dispatch,
    true,
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c1', requestKey: 'k4' }, { child_task_id: 'c3', attempt_id: 'a3' }),
    'CHILD_LIMIT',
  )
  assert.equal(
    register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch,
    false,
  )

  assert.equal(
    register(registry, { rootRunId: 'run-root-2', parentTaskId: 'root-task-2', requestKey: 'k3' }, {
      child_task_id: 'c1',
      attempt_id: 'a1',
    }).dispatch,
    true,
  )
  assert.equal(
    register(registry, { rootRunId: 'run-root-2', parentTaskId: 'c1', requestKey: 'k4' }, {
      child_task_id: 'c2',
      attempt_id: 'a2',
    }).dispatch,
    true,
  )
  assertErrorCode(
    () => register(registry, { rootRunId: 'run-root-2', parentTaskId: 'root-task-2', requestKey: 'k5' }, {
      child_task_id: 'c3',
      attempt_id: 'a3',
    }),
    'CHILD_LIMIT',
  )
})

test('depth and identity records are isolated per root', () => {
  const registry = createDelegationRegistry({ maxDepth: 2, maxChildren: 10 })
  assert.equal(register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch, true)
  assert.equal(
    register(registry, { parentTaskId: 'c1', requestKey: 'k2' }, { child_task_id: 'c2', attempt_id: 'a2' }).dispatch,
    true,
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c2', requestKey: 'k3' }, { child_task_id: 'c3', attempt_id: 'a3' }),
    'DEPTH_EXCEEDED',
  )
  assert.equal(
    register(registry, { rootRunId: 'run-root-2', parentTaskId: 'root-task-2', requestKey: 'k1' }, {
      child_task_id: 'c1',
      attempt_id: 'a1',
    }).dispatch,
    true,
  )
  assert.equal(
    register(registry, { rootRunId: 'run-root-2', parentTaskId: 'c1', requestKey: 'k2' }, {
      child_task_id: 'c2',
      attempt_id: 'a2',
    }).dispatch,
    true,
  )
})

test('registered key replays after depth or child limits are exhausted', () => {
  const registry = createDelegationRegistry({ maxDepth: 1, maxChildren: 1 })
  const first = register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' })
  assert.equal(first.dispatch, true)
  const replay = register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' })
  assert.equal(replay.dispatch, false)
  assert.deepEqual(replay.request, first.request)
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c1', requestKey: 'k2' }, { child_task_id: 'c2', attempt_id: 'a2' }),
    'DEPTH_EXCEEDED',
  )
})

test('T02 dedupe and conflict checks precede parent-chain and limit checks', () => {
  const registry = createDelegationRegistry({ maxDepth: 1, maxChildren: 1 })
  assert.equal(register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch, true)

  assertErrorCode(
    () => register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1', role: 'other' }),
    'DUPLICATE_CONFLICT',
  )
  assert.equal(
    register(registry, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch,
    false,
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'unknown', requestKey: 'k2' }, {
      child_task_id: 'c1',
      attempt_id: 'a2',
    }),
    'DUPLICATE_CHILD_TASK',
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'unknown', requestKey: 'k3' }, {
      child_task_id: 'c2',
      attempt_id: 'a1',
    }),
    'DUPLICATE_ATTEMPT',
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'unknown', requestKey: 'k4' }, {
      child_task_id: 'c3',
      attempt_id: 'a3',
    }),
    'INVALID_PARENT_TASK',
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c1', requestKey: 'k5' }, { child_task_id: 'c4', attempt_id: 'a4' }),
    'DEPTH_EXCEEDED',
  )
})

test('failed checks do not bind roots, consume capacity, or reserve ids', () => {
  const registry = createDelegationRegistry({ maxDepth: 2, maxChildren: 1 })
  assertErrorCode(
    () => register(registry, { parentTaskId: 'unknown' }, { child_task_id: 'c1', attempt_id: 'a1', role: '' }),
    'INVALID_REQUEST',
  )
  assert.equal(
    register(registry, { parentTaskId: 'root-task-1', requestKey: 'k1' }, {
      child_task_id: 'c1',
      attempt_id: 'a1',
    }).dispatch,
    true,
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'unknown', requestKey: 'k2' }, { child_task_id: 'c2', attempt_id: 'a2' }),
    'INVALID_PARENT_TASK',
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c1', requestKey: 'k3' }, {
      child_task_id: 'root-task-1',
      attempt_id: 'a2',
    }),
    'INVALID_REQUEST',
  )
  assertErrorCode(
    () => register(registry, { parentTaskId: 'c1', requestKey: 'k4' }, { child_task_id: 'c2', attempt_id: 'a2' }),
    'CHILD_LIMIT',
  )

  const retryable = createDelegationRegistry({ maxDepth: 2, maxChildren: 3 })
  assert.equal(register(retryable, { requestKey: 'k1' }, { child_task_id: 'c1', attempt_id: 'a1' }).dispatch, true)
  assertErrorCode(
    () => register(retryable, { parentTaskId: 'unknown', requestKey: 'k2' }, {
      child_task_id: 'c2',
      attempt_id: 'a2',
    }),
    'INVALID_PARENT_TASK',
  )
  assertErrorCode(
    () => register(retryable, { parentTaskId: 'c1', requestKey: 'k3' }, {
      child_task_id: 'root-task-1',
      attempt_id: 'a2',
    }),
    'INVALID_REQUEST',
  )
  assert.equal(
    register(retryable, { parentTaskId: 'c1', requestKey: 'k4' }, { child_task_id: 'c2', attempt_id: 'a2' }).dispatch,
    true,
  )
})

test('concurrent registrations respect the child cap exactly', async () => {
  const registry = createDelegationRegistry({ maxChildren: 3 })
  const results = await Promise.all(
    Array.from({ length: 10 }, (_, index) => Promise.resolve().then(() => {
      try {
        return register(registry, { requestKey: `key-${index}` }, {
          child_task_id: `child-${index}`,
          attempt_id: `attempt-${index}`,
        })
      } catch (error) {
        return { error }
      }
    })),
  )
  assert.equal(results.filter(item => item.dispatch === true).length, 3)
  assert.equal(results.filter(item => item.error?.code === 'CHILD_LIMIT').length, 7)
})

test('near-simultaneous replay at the child cap dispatches once', async () => {
  const registry = createDelegationRegistry({ maxChildren: 1 })
  const outcomes = await Promise.all(
    Array.from({ length: 8 }, () => Promise.resolve().then(() => register(
      registry,
      { requestKey: 'k1' },
      { child_task_id: 'c1', attempt_id: 'a1' },
    ))),
  )
  assert.equal(outcomes.filter(outcome => outcome.dispatch).length, 1)
  assert.equal(outcomes.filter(outcome => !outcome.dispatch).length, 7)
})
