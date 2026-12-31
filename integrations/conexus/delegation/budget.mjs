/*
 * Serial budgeted call adapter for the trusted Host (T05).
 *
 * Integration boundary: this module is a thin serial adapter over the #24
 * control('reserve'/'dispatch'/'settle', args) ledger. The trusted Host owns
 * root/task ledger binding, hard limits, canonical call identity, real
 * usage accounting, cancellation signals, and settlement persistence. This
 * adapter never opens or implements a ledger, never infers usage, and never
 * treats a local error or abort as a zero-cost settlement. Runtime wiring
 * into #23 is T07.
 */

const STABLE_CODE = /^[A-Z_]{1,80}$/
const PURPOSES = new Set(['normal', 'retry', 'schema_repair'])
const RESERVATION_KEYS = new Set([
  'call_id',
  'identity',
  'kind',
  'name',
  'purpose',
  'input_tokens_bound',
  'cost_bound_micros',
])

function fail(code, detail) {
  const error = new Error('Budgeted call denied.')
  error.code = code
  if (detail?.status === 'blocked' || detail?.status === 'failed') {
    error.status = detail.status
    error.reason = typeof detail.reason === 'string' && detail.reason.trim() ? detail.reason : code
  }
  throw error
}

function fromControl(error, fallback) {
  const code = typeof error?.code === 'string' && STABLE_CODE.test(error.code) ? error.code : fallback
  // Only an invoked child can supply a structured failure, never the ledger.
  fail(code, fallback === 'CALL_FAILED' ? error : undefined)
}

function isPlainObject(value) {
  if (value === null || typeof value !== 'object') return false
  const proto = Object.getPrototypeOf(value)
  return proto === Object.prototype || proto === null
}

function isNonNegativeSafeInteger(value) {
  return Number.isSafeInteger(value) && value >= 0
}

function isPositiveSafeInteger(value) {
  return Number.isSafeInteger(value) && value > 0
}

function isAborted(signal) {
  return signal !== undefined && signal.aborted === true
}

function deepFreeze(value) {
  if (value === null || typeof value !== 'object' || Object.isFrozen(value)) return value
  Object.freeze(value)
  for (const key of Reflect.ownKeys(value)) {
    deepFreeze(value[key])
  }
  return value
}

function freezeReservation(reservation) {
  if (!isPlainObject(reservation)) fail('BUDGET_UNVERIFIABLE')
  let copy
  try {
    copy = structuredClone(reservation)
  } catch {
    fail('BUDGET_UNVERIFIABLE')
  }
  const keys = Reflect.ownKeys(copy)
  if (!keys.every(key => typeof key === 'string' && RESERVATION_KEYS.has(key))) fail('BUDGET_UNVERIFIABLE')
  if (typeof copy.call_id !== 'string' || copy.call_id.length === 0 || copy.call_id.length > 200) {
    fail('BUDGET_UNVERIFIABLE')
  }
  if (!isPlainObject(copy.identity) || Reflect.ownKeys(copy.identity).length === 0) fail('BUDGET_UNVERIFIABLE')
  if (copy.kind !== 'model' && copy.kind !== 'tool') fail('BUDGET_UNVERIFIABLE')
  if (typeof copy.name !== 'string' || copy.name.length === 0 || copy.name.length > 100) fail('BUDGET_UNVERIFIABLE')
  if (copy.purpose !== undefined && !PURPOSES.has(copy.purpose)) fail('BUDGET_UNVERIFIABLE')

  const boundKey = copy.kind === 'model' ? 'input_tokens_bound' : 'cost_bound_micros'
  const otherKey = copy.kind === 'model' ? 'cost_bound_micros' : 'input_tokens_bound'
  if (Object.hasOwn(copy, otherKey) || !isNonNegativeSafeInteger(copy[boundKey])) fail('BUDGET_UNVERIFIABLE')
  return deepFreeze(copy)
}

function usageOf(value) {
  return isPlainObject(value) ? value : null
}

export async function runBudgetedCall({ control, reservation, invoke, signal } = {}) {
  if (typeof control !== 'function' || typeof invoke !== 'function') fail('BUDGET_UNVERIFIABLE')
  if (
    signal !== undefined
    && (typeof signal !== 'object' || signal === null || typeof signal.aborted !== 'boolean')
  ) {
    fail('BUDGET_UNVERIFIABLE')
  }
  const frozen = freezeReservation(reservation)
  if (isAborted(signal)) fail('CANCELLED')

  let reserved
  try {
    reserved = await control('reserve', frozen)
  } catch (error) {
    fromControl(error, 'BUDGET_UNVERIFIABLE')
  }
  if (isPlainObject(reserved) && reserved.dispatch === false) {
    if (isAborted(signal)) fail('CANCELLED')
    return { dispatch: false }
  }
  if (!isPlainObject(reserved) || reserved.dispatch !== true) fail('BUDGET_UNVERIFIABLE')

  const { call_id: callId, identity } = frozen
  let settled = false
  const settle = async (outcome, usage, errorCode = null) => {
    if (settled) return
    settled = true
    const args = { call_id: callId, identity, outcome, usage: usage ?? null }
    if (errorCode !== null) args.error_code = errorCode
    try {
      await control('settle', args)
    } catch (error) {
      fromControl(error, 'SETTLEMENT_FAILED')
    }
  }

  if (reserved.call_id !== callId) {
    await settle('invalid', null, 'BUDGET_UNVERIFIABLE')
    fail('BUDGET_UNVERIFIABLE')
  }
  const maxTokens = frozen.kind === 'model' ? reserved.max_output_tokens : undefined
  if (frozen.kind === 'model' && !isPositiveSafeInteger(maxTokens)) {
    await settle('invalid', null, 'BUDGET_UNVERIFIABLE')
    fail('BUDGET_UNVERIFIABLE')
  }
  if (isAborted(signal)) {
    await settle('cancelled', null)
    fail('CANCELLED')
  }

  try {
    await control('dispatch', { call_id: callId, identity })
  } catch (error) {
    await settle('failed', null, 'DISPATCH_FAILED')
    fromControl(error, 'DISPATCH_FAILED')
  }
  if (isAborted(signal)) {
    await settle('cancelled', null)
    fail('CANCELLED')
  }

  let result
  try {
    result = await invoke({ maxTokens, signal })
  } catch (error) {
    const usage = usageOf(error?.usage)
    if (isAborted(signal)) {
      await settle('cancelled', usage)
      fail('CANCELLED')
    }
    await settle('failed', usage, 'CALL_FAILED')
    fromControl(error, 'CALL_FAILED')
  }
  const usage = usageOf(result?.usage)
  if (isAborted(signal)) {
    await settle('cancelled', usage)
    fail('CANCELLED')
  }
  if (!isPlainObject(result) || !Object.hasOwn(result, 'value')) {
    await settle('invalid', usage, 'CALL_INVALID')
    fail('CALL_INVALID')
  }
  await settle('succeeded', usage)
  if (isAborted(signal)) fail('CANCELLED')
  return { dispatch: true, value: result.value }
}
