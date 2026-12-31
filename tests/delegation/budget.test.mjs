import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runBudgetedCall } from '../../integrations/conexus/delegation/budget.mjs'

const MARKER = 'SECRET_TOKEN_987'

function modelReservation(overrides = {}) {
  return {
    call_id: 'call-1',
    identity: { role: 'reviewer', task_id: 'task-1', child_task_id: 'child-1' },
    kind: 'model',
    name: 'completion',
    input_tokens_bound: 100,
    ...overrides,
  }
}

function toolReservation(overrides = {}) {
  return {
    call_id: 'call-1',
    identity: { role: 'reviewer', task_id: 'task-1', child_task_id: 'child-1' },
    kind: 'tool',
    name: 'research-find',
    cost_bound_micros: 0,
    ...overrides,
  }
}

function createControl(overrides = {}) {
  const calls = []
  const state = { reserved: false, dispatched: false, settlements: [] }
  const control = async (operation, args) => {
    calls.push({ operation, args })
    if (overrides[operation]) return overrides[operation](args, state)
    if (operation === 'reserve') {
      state.reserved = true
      return { dispatch: true, call_id: args.call_id, kind: args.kind, max_output_tokens: args.kind === 'model' ? 128 : 0 }
    }
    if (operation === 'dispatch') {
      state.dispatched = true
      return { dispatched: true }
    }
    if (operation === 'settle') {
      state.settlements.push(args)
      return args
    }
    throw new Error('Unexpected control operation')
  }
  return { control, calls, state }
}

function assertErrorCode(fn, code) {
  return assert.rejects(fn, error => {
    assert.equal(error.code, code)
    assert.equal(typeof error.message, 'string')
    assert.ok(error.message.length > 0)
    assert.ok(!error.message.includes(MARKER))
    return true
  })
}

test('model call follows reserve, dispatch, invoke, settle order with frozen reservation copy', async () => {
  const { control, calls } = createControl()
  const reservation = modelReservation()
  const usage = { input_tokens: 10, output_tokens: 4, total_tokens: 14, cost_micros: 3 }
  const invoke = async args => {
    assert.equal(args.maxTokens, 128)
    assert.equal(args.signal, undefined)
    return { value: { answer: 'ok' }, usage }
  }
  const result = await runBudgetedCall({ control, reservation, invoke })
  assert.deepEqual(result, { dispatch: true, value: { answer: 'ok' } })
  assert.deepEqual(calls.map(item => item.operation), ['reserve', 'dispatch', 'settle'])
  assert.equal(Object.isFrozen(calls[0].args), true)
  assert.deepEqual(calls[1].args, { call_id: 'call-1', identity: reservation.identity })
  assert.deepEqual(calls[2].args, {
    call_id: 'call-1',
    identity: reservation.identity,
    outcome: 'succeeded',
    usage,
  })
  reservation.call_id = 'mutated'
  reservation.identity.role = 'mutated'
  assert.equal(calls[0].args.call_id, 'call-1')
  assert.equal(calls[0].args.identity.role, 'reviewer')
})

test('tool call uses cost_bound_micros and succeeds without max output tokens', async () => {
  const { control, calls } = createControl()
  const invoke = async args => {
    assert.equal(args.maxTokens, undefined)
    return { value: 'found', usage: { cost_micros: 0 } }
  }
  const result = await runBudgetedCall({ control, reservation: toolReservation(), invoke })
  assert.deepEqual(result, { dispatch: true, value: 'found' })
  assert.equal(calls[0].args.input_tokens_bound, undefined)
  assert.equal(calls[0].args.cost_bound_micros, 0)
  assert.equal(calls[2].args.outcome, 'succeeded')
})

test('replay dispatch:false returns immediately without dispatch, invoke, or settle', async () => {
  const { control, calls } = createControl({
    reserve: () => ({ dispatch: false, call_id: 'call-1' }),
  })
  let invoked = false
  const result = await runBudgetedCall({
    control,
    reservation: modelReservation(),
    invoke: async () => { invoked = true; return { value: 'never' } },
  })
  assert.deepEqual(result, { dispatch: false })
  assert.deepEqual(calls.map(item => item.operation), ['reserve'])
  assert.equal(invoked, false)
})

test('reservation validation rejects missing bound, bad fields, and unknown fields before reserve', async () => {
  const invalid = [
    undefined,
    null,
    [],
    { ...modelReservation(), input_tokens_bound: undefined },
    { ...modelReservation(), input_tokens_bound: -1 },
    { ...modelReservation(), input_tokens_bound: 1.5 },
    { ...modelReservation(), input_tokens_bound: Number.MAX_SAFE_INTEGER + 1 },
    { ...modelReservation(), input_tokens_bound: '100' },
    { ...modelReservation(), cost_bound_micros: 0 },
    { ...toolReservation(), cost_bound_micros: undefined },
    { ...toolReservation(), cost_bound_micros: -1 },
    { ...toolReservation(), cost_bound_micros: 1.5 },
    { ...toolReservation(), input_tokens_bound: 10 },
    { ...modelReservation(), call_id: '' },
    { ...modelReservation(), call_id: 'x'.repeat(201) },
    { ...modelReservation(), identity: {} },
    { ...modelReservation(), identity: null },
    { ...modelReservation(), kind: 'other' },
    { ...modelReservation(), name: '' },
    { ...modelReservation(), purpose: 'retry_forever' },
    { ...modelReservation(), extra: true },
  ]
  for (const reservation of invalid) {
    const { control, calls } = createControl()
    await assertErrorCode(
      () => runBudgetedCall({
        control,
        reservation,
        invoke: async () => ({ value: 'never' }),
      }),
      'BUDGET_UNVERIFIABLE',
    )
    assert.equal(calls.length, 0)
  }
})

test('reserve rejection preserves stable error code without dispatch or settle', async () => {
  for (const code of ['BUDGET_EXHAUSTED', 'BUDGET_UNVERIFIABLE', 'CURRENCY_MISMATCH']) {
    const { control, calls } = createControl({
      reserve: async () => { throw Object.assign(new Error(MARKER), { code }) },
    })
    await assertErrorCode(
      () => runBudgetedCall({ control, reservation: modelReservation(), invoke: async () => ({ value: 'never' }) }),
      code,
    )
    assert.deepEqual(calls.map(item => item.operation), ['reserve'])
  }
  const { control, calls } = createControl({
    reserve: async () => { throw new Error(MARKER) },
  })
  await assertErrorCode(
    () => runBudgetedCall({ control, reservation: modelReservation(), invoke: async () => ({ value: 'never' }) }),
    'BUDGET_UNVERIFIABLE',
  )
  assert.equal(calls.length, 1)
})

test('non-explicit dispatch or mismatched reserve response never invokes and settles invalid once', async () => {
  const ambiguous = createControl({ reserve: () => ({ dispatch: 'true', call_id: 'call-1' }) })
  await assertErrorCode(
    () => runBudgetedCall({
      control: ambiguous.control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'never' }),
    }),
    'BUDGET_UNVERIFIABLE',
  )
  assert.deepEqual(ambiguous.calls.map(item => item.operation), ['reserve'])

  for (const response of [
    { dispatch: true, call_id: 'other-call', max_output_tokens: 128 },
    { dispatch: true, call_id: 'call-1', max_output_tokens: 0 },
    { dispatch: true, call_id: 'call-1', max_output_tokens: 1.5 },
    { dispatch: true, call_id: 'call-1' },
  ]) {
    const { control, calls, state } = createControl({ reserve: () => response })
    await assertErrorCode(
      () => runBudgetedCall({
        control,
        reservation: modelReservation(),
        invoke: async () => ({ value: 'never' }),
      }),
      'BUDGET_UNVERIFIABLE',
    )
    assert.deepEqual(calls.map(item => item.operation), ['reserve', 'settle'])
    assert.equal(state.settlements[0].outcome, 'invalid')
    assert.equal(state.settlements[0].usage, null)
  }
})

test('pre-cancellation never reserves', async () => {
  const { control, calls } = createControl()
  const controller = new AbortController()
  controller.abort()
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'never' }),
      signal: controller.signal,
    }),
    'CANCELLED',
  )
  assert.equal(calls.length, 0)
})

test('cancellation after reserve or dispatch settles cancelled exactly once', async () => {
  const controller1 = new AbortController()
  const afterReserve = createControl({
    reserve: async args => {
      controller1.abort()
      return { dispatch: true, call_id: args.call_id, max_output_tokens: 32 }
    },
  })
  await assertErrorCode(
    () => runBudgetedCall({
      control: afterReserve.control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'never' }),
      signal: controller1.signal,
    }),
    'CANCELLED',
  )
  assert.deepEqual(afterReserve.calls.map(item => item.operation), ['reserve', 'settle'])
  assert.equal(afterReserve.state.settlements[0].outcome, 'cancelled')
  assert.equal(afterReserve.state.settlements[0].usage, null)

  const controller2 = new AbortController()
  const afterDispatch = createControl({
    dispatch: async () => { controller2.abort(); return { dispatched: true } },
  })
  let invoked = false
  await assertErrorCode(
    () => runBudgetedCall({
      control: afterDispatch.control,
      reservation: modelReservation(),
      invoke: async () => { invoked = true; return { value: 'never' } },
      signal: controller2.signal,
    }),
    'CANCELLED',
  )
  assert.equal(invoked, false)
  assert.deepEqual(afterDispatch.state.settlements, [{
    call_id: 'call-1',
    identity: modelReservation().identity,
    outcome: 'cancelled',
    usage: null,
  }])
})

test('cancellation during invoke waits for real usage, settles cancelled, never returns success', async () => {
  const controller = new AbortController()
  const { control, calls, state } = createControl()
  let release
  const pending = new Promise(resolve => { release = resolve })
  const usage = { input_tokens: 12, output_tokens: 3, total_tokens: 15, cost_micros: 6 }
  const run = runBudgetedCall({
    control,
    reservation: modelReservation(),
    invoke: async () => {
      const result = await pending
      controller.abort()
      return result
    },
    signal: controller.signal,
  })
  release({ value: 'late-success', usage })
  await assertErrorCode(() => run, 'CANCELLED')
  assert.deepEqual(calls.map(item => item.operation), ['reserve', 'dispatch', 'settle'])
  assert.equal(state.settlements.length, 1)
  assert.equal(state.settlements[0].outcome, 'cancelled')
  assert.deepEqual(state.settlements[0].usage, usage)
})

test('cancellation with invoke rejection settles cancelled using error usage', async () => {
  const controller = new AbortController()
  const { control, state } = createControl()
  const usage = { total_tokens: 8, cost_micros: 2 }
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => {
        controller.abort()
        throw Object.assign(new Error(MARKER), { usage })
      },
      signal: controller.signal,
    }),
    'CANCELLED',
  )
  assert.equal(state.settlements.length, 1)
  assert.equal(state.settlements[0].outcome, 'cancelled')
  assert.deepEqual(state.settlements[0].usage, usage)
})

test('invoke exception settles failed with real usage or null, never fabricated zero usage', async () => {
  const usage = { total_tokens: 5, cost_micros: 1 }
  const withUsage = createControl()
  await assertErrorCode(
    () => runBudgetedCall({
      control: withUsage.control,
      reservation: modelReservation(),
      invoke: async () => { throw Object.assign(new Error(MARKER), { usage }) },
    }),
    'CALL_FAILED',
  )
  assert.equal(withUsage.state.settlements.length, 1)
  assert.equal(withUsage.state.settlements[0].outcome, 'failed')
  assert.deepEqual(withUsage.state.settlements[0].usage, usage)

  const noUsage = createControl()
  await assertErrorCode(
    () => runBudgetedCall({
      control: noUsage.control,
      reservation: modelReservation(),
      invoke: async () => { throw new Error(MARKER) },
    }),
    'CALL_FAILED',
  )
  assert.equal(noUsage.state.settlements[0].outcome, 'failed')
  assert.equal(noUsage.state.settlements[0].usage, null)
})

test('dispatch failure settles failed once without invoking', async () => {
  const { control, calls, state } = createControl({
    dispatch: async () => { throw Object.assign(new Error(MARKER), { code: 'INVALID_STATE' }) },
  })
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'never' }),
    }),
    'INVALID_STATE',
  )
  assert.deepEqual(calls.map(item => item.operation), ['reserve', 'dispatch', 'settle'])
  assert.equal(state.settlements[0].outcome, 'failed')
  assert.equal(state.settlements[0].usage, null)
})

test('settlement failure does not retry or return business success', async () => {
  let attempts = 0
  const { control, calls } = createControl({
    settle: async () => {
      attempts += 1
      throw Object.assign(new Error(MARKER), { code: 'STORAGE_UNAVAILABLE' })
    },
  })
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'should-not-return', usage: null }),
    }),
    'STORAGE_UNAVAILABLE',
  )
  assert.equal(attempts, 1)
  assert.deepEqual(calls.map(item => item.operation), ['reserve', 'dispatch', 'settle'])
})

test('malformed invoke result settles invalid once', async () => {
  const { control, state } = createControl()
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => ({ usage: { total_tokens: 2 } }),
    }),
    'CALL_INVALID',
  )
  assert.equal(state.settlements.length, 1)
  assert.equal(state.settlements[0].outcome, 'invalid')
  assert.deepEqual(state.settlements[0].usage, { total_tokens: 2 })
})

test('cancellation during successful settle throws CANCELLED without returning success or settling twice', async () => {
  const controller = new AbortController()
  const { control, calls } = createControl({
    settle: async args => { controller.abort(); return args },
  })
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'late-success', usage: { total_tokens: 4 } }),
      signal: controller.signal,
    }),
    'CANCELLED',
  )
  assert.deepEqual(calls.map(item => item.operation), ['reserve', 'dispatch', 'settle'])
  const settlements = calls.filter(item => item.operation === 'settle')
  assert.equal(settlements.length, 1)
  assert.equal(settlements[0].args.outcome, 'succeeded')
})

test('cancellation during replay reserve throws CANCELLED without dispatch, invoke, or settle', async () => {
  const controller = new AbortController()
  const { control, calls } = createControl({
    reserve: async () => {
      controller.abort()
      return { dispatch: false, call_id: 'call-1' }
    },
  })
  await assertErrorCode(
    () => runBudgetedCall({
      control,
      reservation: modelReservation(),
      invoke: async () => ({ value: 'never' }),
      signal: controller.signal,
    }),
    'CANCELLED',
  )
  assert.deepEqual(calls.map(item => item.operation), ['reserve'])
})
