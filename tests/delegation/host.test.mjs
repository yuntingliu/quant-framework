import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { test } from 'node:test'
import { createDelegationDemo } from '../../examples/conexus/delegation/demo.mjs'

const MARKER = 'SECRET_MODEL_DATA'

function rejectsCode(fn, code) {
  return assert.rejects(fn, error => {
    assert.equal(error.code, code)
    assert.ok(!error.message.includes(MARKER))
    return true
  })
}

function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

test('demo delegates through the real core executor and persists an accepted receipt', async () => {
  const demo = createDelegationDemo()
  const receipt = await demo.host.delegate(demo.context, demo.request)
  assert.equal(receipt.status, 'accepted')
  assert.equal(receipt.identity.child_task_id, 'demo-child')
  assert.equal(demo.receipts.length, 1)
  assert.equal(demo.ledger.requests.size, 6)
  assert.deepEqual(demo.ledger.events.filter(event => event.operation === 'settle').map(event => event.outcome), [
    'succeeded', 'succeeded', 'succeeded', 'succeeded', 'succeeded', 'succeeded',
  ])
  assert.ok(demo.events.some(event => event.type === 'delegation_accepted'))
})

test('identical retry returns the stored receipt without another execution', async () => {
  const demo = createDelegationDemo()
  const first = await demo.host.delegate(demo.context, demo.request)
  const original = structuredClone(first)
  const count = demo.ledger.requests.size
  first.identity.child_task_id = 'tampered'
  first.reference_sha256[0].sha256 = '0'.repeat(64)
  const second = await demo.host.delegate(demo.context, demo.request)
  assert.deepEqual(second, original)
  assert.deepEqual(demo.receipts[0], original)
  assert.equal(demo.ledger.requests.size, count)
})

test('live grant revocation denies an unapproved tool', async () => {
  const demo = createDelegationDemo({ currentGrant: { tools: [], write_scopes: [], allow_execution: false } })
  await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'PERMISSION_DENIED')
  assert.equal(demo.receipts.length, 0)
})

test('unverifiable or exhausted budgets deny before model execution', async () => {
  const unverifiable = createDelegationDemo({ remainingBudget: async () => ({ timeout_ms: 1000, max_tokens: 1, max_cost_micros: 10 }) })
  await rejectsCode(() => unverifiable.host.delegate(unverifiable.context, unverifiable.request), 'BUDGET_UNVERIFIABLE')
  assert.equal(unverifiable.ledger.requests.size, 0)

  const exhausted = createDelegationDemo({
    control: async () => { throw Object.assign(new Error(MARKER), { code: 'BUDGET_EXHAUSTED' }) },
  })
  await rejectsCode(() => exhausted.host.delegate(exhausted.context, exhausted.request), 'BUDGET_EXHAUSTED')
})

test('model cost upper bound is checked before any billable call and zero is valid', async () => {
  const over = createDelegationDemo({ modelCostBoundMicros: async () => 1001 })
  await rejectsCode(() => over.host.delegate(over.context, over.request), 'BUDGET_EXHAUSTED')
  assert.equal(over.ledger.requests.size, 0)

  const invalid = createDelegationDemo({ modelCostBoundMicros: async () => -1 })
  await rejectsCode(() => invalid.host.delegate(invalid.context, invalid.request), 'BUDGET_UNVERIFIABLE')
  assert.equal(invalid.ledger.requests.size, 0)

  const zero = createDelegationDemo({ modelCostBoundMicros: async () => 0 })
  assert.equal((await zero.host.delegate(zero.context, zero.request)).status, 'accepted')
})

test('submit accepts only one structural payload and rejects forged result fields', async () => {
  const forged = createDelegationDemo({
    callModel: async () => ({
      value: { content: null, tool_calls: [{ id: 'submit-1', type: 'function', function: { name: 'submit_result', arguments: JSON.stringify({
        result: { rows: 2 }, evidence_refs: [{ id: 'evidence-1' }], output_refs: [], status: 'completed',
      }) } }] },
      usage: { total_tokens: 1, cost_micros: 0 },
    }),
  })
  await rejectsCode(() => forged.host.delegate(forged.context, forged.request), 'INVALID_SUBMIT')
  assert.equal(forged.receipts.length, 0)

  const duplicate = createDelegationDemo({
    callModel: async () => ({
      value: { content: null, tool_calls: ['submit-1', 'submit-2'].map(id => ({
        id, type: 'function', function: { name: 'submit_result', arguments: JSON.stringify({
          result: { rows: 2 }, evidence_refs: [{ id: 'evidence-1' }], output_refs: [],
        }) },
      })) },
      usage: { total_tokens: 1, cost_micros: 0 },
    }),
  })
  await rejectsCode(() => duplicate.host.delegate(duplicate.context, duplicate.request), 'DUPLICATE_SUBMIT')
})

test('submit_result requires an output_refs array and accepts an explicit empty array', async () => {
  const evidenceRefs = [{
    id: 'evidence-1',
    sha256: createHash('sha256').update('row count verified against frozen data').digest('hex'),
  }]
  for (const outputRefs of [undefined, null, {}, 'output-1']) {
    const demo = createDelegationDemo({
      callModel: async () => ({
        value: { content: null, tool_calls: [{ id: 'submit-1', type: 'function', function: { name: 'submit_result', arguments: JSON.stringify({
          result: { rows: 2 }, evidence_refs: evidenceRefs, output_refs: outputRefs,
        }) } }] },
        usage: { total_tokens: 1, cost_micros: 0 },
      }),
    })
    await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'INVALID_SUBMIT')
    assert.equal(demo.receipts.length, 0)
  }

  let turn = 0
  const empty = createDelegationDemo({
    callModel: async () => {
      turn += 1
      return {
        value: { content: null, tool_calls: turn === 1
          ? [{ id: 'submit-1', type: 'function', function: { name: 'submit_result', arguments: JSON.stringify({
            result: { rows: 2 }, evidence_refs: evidenceRefs, output_refs: [],
          }) } }]
          : [{ id: 'complete-1', type: 'function', function: { name: 'complete', arguments: '{"status":"done","summary":"done"}' } }] },
        usage: { total_tokens: 1, cost_micros: 0 },
      }
    },
  })
  assert.equal((await empty.host.delegate(empty.context, empty.request)).status, 'accepted')
})

test('real operation cancellation is rechecked immediately before execution', async () => {
  const demo = createDelegationDemo({
    executeOperation: async () => {
      demo.host.cancel()
      return { value: { rows: 2 }, usage: { total_tokens: 3, cost_micros: 1 } }
    },
  })
  await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'CANCELLED')
  assert.equal(demo.receipts.length, 0)
})

test('reference evidence failure prevents receipt persistence', async () => {
  const demo = createDelegationDemo({
    resolveRef: async reference => reference.id === 'evidence-1' ? Buffer.from('tampered') : demo.artifacts.get(reference.id),
  })
  await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'REFERENCE_DIGEST_MISMATCH')
  assert.equal(demo.receipts.length, 0)
})

test('cancellation waits for in-flight usage, settles cancelled, and never accepts', async () => {
  const started = deferred()
  const release = deferred()
  const demo = createDelegationDemo({
    callModel: async () => {
      started.resolve()
      await release.promise
      return { value: { content: null, tool_calls: [] }, usage: { total_tokens: 7, cost_micros: 1 } }
    },
  })
  const run = demo.host.delegate(demo.context, demo.request)
  await started.promise
  demo.host.cancel()
  release.resolve()
  await rejectsCode(() => run, 'CANCELLED')
  assert.equal(demo.receipts.length, 0)
  assert.ok(demo.ledger.events.some(event => event.operation === 'settle' && event.outcome === 'cancelled'))
})

test('timeout aborts in-flight work and cannot return success', async () => {
  const demo = createDelegationDemo({
    callModel: async () => {
      await new Promise(resolve => setTimeout(resolve, 20))
      return { value: { content: null, tool_calls: [] }, usage: { total_tokens: 7, cost_micros: 1 } }
    },
  })
  const request = { ...demo.request, budget: { ...demo.request.budget, timeout_ms: 5 } }
  await rejectsCode(() => demo.host.delegate(demo.context, request), 'TIMEOUT')
  assert.equal(demo.receipts.length, 0)
})

test('done without submit, blocked completion, and rejected receipt cannot succeed', async () => {
  const noSubmit = createDelegationDemo({
    callModel: async () => ({
      value: { content: null, tool_calls: [{ id: 'complete-1', type: 'function', function: { name: 'complete', arguments: '{"status":"done","summary":"done"}' } }] },
      usage: { total_tokens: 1, cost_micros: 0 },
    }),
  })
  await rejectsCode(() => noSubmit.host.delegate(noSubmit.context, noSubmit.request), 'RESULT_MISSING')

  const blocked = createDelegationDemo({
    callModel: async () => ({
      value: { content: null, tool_calls: [{ id: 'complete-1', type: 'function', function: { name: 'complete', arguments: '{"status":"blocked","summary":"blocked","blocker":"missing"}' } }] },
      usage: { total_tokens: 1, cost_micros: 0 },
    }),
  })
  await rejectsCode(() => blocked.host.delegate(blocked.context, blocked.request), 'DELEGATION_NOT_DONE')

  const rejected = createDelegationDemo({ saveReceipt: async () => false })
  await rejectsCode(() => rejected.host.delegate(rejected.context, rejected.request), 'RECEIPT_REJECTED')
})

test('operation changes between authorization and execution are denied', async () => {
  let resolutions = 0
  const demo = createDelegationDemo({
    resolveOperation: async ({ name }) => {
      resolutions += 1
      return { name, costBoundMicros: resolutions === 1 ? 0 : 1 }
    },
  })
  await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'OPERATION_CHANGED')
})

test('missing usage is unverifiable and a Host permits only one active delegation', async () => {
  const noUsage = createDelegationDemo({
    callModel: async () => ({ value: { content: null, tool_calls: [] }, usage: null }),
  })
  await rejectsCode(() => noUsage.host.delegate(noUsage.context, noUsage.request), 'BUDGET_UNVERIFIABLE')

  const started = deferred()
  const release = deferred()
  const busy = createDelegationDemo({ callModel: async () => { started.resolve(); await release.promise; return { value: { content: null, tool_calls: [] }, usage: { total_tokens: 1, cost_micros: 0 } } } })
  const first = busy.host.delegate(busy.context, busy.request)
  await started.promise
  await rejectsCode(() => busy.host.delegate(busy.context, busy.request), 'DELEGATION_BUSY')
  busy.host.cancel()
  release.resolve()
  await rejectsCode(() => first, 'CANCELLED')
})

test('model failure allows the same child to retry with a fresh attempt_id', async () => {
  let demo
  let turn = 0
  const toolCall = (id, name, args) => ({
    id, type: 'function', function: { name, arguments: JSON.stringify(args) },
  })
  demo = createDelegationDemo({
    callModel: async ({ identity }) => {
      if (identity.attempt_id === 'demo-attempt') {
        throw Object.assign(new Error('model unavailable'), {
          code: 'CALL_FAILED',
          usage: { total_tokens: 1, cost_micros: 0 },
        })
      }
      turn += 1
      const usage = { total_tokens: 7, cost_micros: 1 }
      const ref = id => ({ id, sha256: createHash('sha256').update(demo.artifacts.get(id)).digest('hex') })
      if (turn === 1) {
        return { value: { content: null, tool_calls: [toolCall('count-1', 'count_rows', {})] }, usage }
      }
      if (turn === 2) {
        return {
          value: { content: null, tool_calls: [toolCall('submit-1', 'submit_result', {
            result: { rows: 2 }, evidence_refs: [ref('evidence-1')], output_refs: [ref('output-1')],
          })] },
          usage,
        }
      }
      return {
        value: { content: null, tool_calls: [toolCall('complete-1', 'complete', { status: 'done', summary: 'Counted 2 rows.' })] },
        usage,
      }
    },
  })

  await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'CALL_FAILED')
  assert.equal(demo.receipts.length, 0)
  await rejectsCode(() => demo.host.delegate(demo.context, demo.request), 'DUPLICATE_ATTEMPT')

  const retry = { ...demo.request, attempt_id: 'demo-attempt-2' }
  const receipt = await demo.host.delegate(demo.context, retry)
  assert.equal(receipt.status, 'accepted')
  assert.equal(receipt.identity.attempt_id, 'demo-attempt-2')
  assert.equal(demo.receipts.length, 1)
  assert.ok([...demo.ledger.requests.values()].some(row => row.identity.attempt_id === 'demo-attempt-2'))
  assert.ok(demo.ledger.events.some(event => event.operation === 'settle' && event.outcome === 'failed'))

  const count = demo.ledger.requests.size
  assert.deepEqual(await demo.host.delegate(demo.context, retry), receipt)
  assert.equal(demo.ledger.requests.size, count)
  await rejectsCode(
    () => demo.host.delegate({ ...demo.context, requestKey: 'demo-key-new' }, { ...demo.request, attempt_id: 'demo-attempt-3' }),
    'DUPLICATE_CHILD_TASK',
  )
})

test('cancellation during saveReceipt still accepts and replays the receipt', async () => {
  let demo
  demo = createDelegationDemo({
    saveReceipt: async receipt => {
      demo.host.cancel()
      demo.receipts.push(receipt)
      return true
    },
  })
  const receipt = await demo.host.delegate(demo.context, demo.request)
  assert.equal(receipt.status, 'accepted')
  assert.equal(demo.receipts.length, 1)
  assert.deepEqual(await demo.host.delegate(demo.context, demo.request), receipt)
  assert.equal(demo.receipts.length, 1)
  assert.ok(demo.events.some(event => event.type === 'delegation_accepted'))
})

test('blocked completion and failed model pass through status and reason without acceptance', async () => {
  const blocked = createDelegationDemo({
    callModel: async () => ({
      value: { content: null, tool_calls: [{ id: 'complete-1', type: 'function', function: { name: 'complete', arguments: '{"status":"blocked","summary":"blocked","blocker":"missing evidence"}' } }] },
      usage: { total_tokens: 1, cost_micros: 0 },
    }),
  })
  await assert.rejects(() => blocked.host.delegate(blocked.context, blocked.request), error => {
    assert.equal(error.code, 'DELEGATION_NOT_DONE')
    assert.equal(error.status, 'blocked')
    assert.equal(error.reason, 'missing evidence')
    assert.equal(error.result.child_task_id, blocked.request.child_task_id)
    assert.equal(error.result.attempt_id, blocked.request.attempt_id)
    assert.equal(error.result.status, 'blocked')
    assert.equal(error.result.reason, 'missing evidence')
    assert.ok(!error.message.includes('missing evidence'))
    return true
  })
  assert.equal(blocked.receipts.length, 0)

  const failed = createDelegationDemo({
    callModel: async () => {
      throw Object.assign(new Error('provider down'), {
        code: 'CALL_FAILED',
        status: 'failed',
        reason: 'upstream unavailable',
        usage: { total_tokens: 1, cost_micros: 0 },
      })
    },
  })
  await assert.rejects(() => failed.host.delegate(failed.context, failed.request), error => {
    assert.equal(error.code, 'CALL_FAILED')
    assert.equal(error.status, 'failed')
    assert.equal(error.reason, 'upstream unavailable')
    assert.equal(error.result.status, 'failed')
    assert.equal(error.result.reason, 'upstream unavailable')
    assert.ok(!error.message.includes('upstream unavailable'))
    return true
  })
  assert.equal(failed.receipts.length, 0)
})

test('timeout and explicit cancellation produce distinct codes', async () => {
  const timedOut = createDelegationDemo({
    callModel: async () => {
      await new Promise(resolve => setTimeout(resolve, 30))
      return { value: { content: null, tool_calls: [] }, usage: { total_tokens: 1, cost_micros: 0 } }
    },
  })
  const request = { ...timedOut.request, budget: { ...timedOut.request.budget, timeout_ms: 5 } }
  await rejectsCode(() => timedOut.host.delegate(timedOut.context, request), 'TIMEOUT')
  assert.equal(timedOut.receipts.length, 0)

  const started = deferred()
  const release = deferred()
  const cancelled = createDelegationDemo({
    callModel: async () => {
      started.resolve()
      await release.promise
      return { value: { content: null, tool_calls: [] }, usage: { total_tokens: 1, cost_micros: 0 } }
    },
  })
  const run = cancelled.host.delegate(cancelled.context, cancelled.request)
  await started.promise
  cancelled.host.cancel('timeout') // A caller-supplied reason is still explicit cancellation.
  release.resolve()
  await rejectsCode(() => run, 'CANCELLED')
  assert.equal(cancelled.receipts.length, 0)
})

test('an unstructured provider failure exposes only a stable reason', async () => {
  const demo = createDelegationDemo({
    callModel: async () => { throw Object.assign(new Error(MARKER), { reason: MARKER }) },
  })
  await assert.rejects(demo.host.delegate(demo.context, demo.request), {
    code: 'CALL_FAILED', status: 'failed', reason: 'CALL_FAILED',
  })
  assert.ok(!JSON.stringify(demo.events).includes(MARKER))
})
