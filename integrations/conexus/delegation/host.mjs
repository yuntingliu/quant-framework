/*
 * Trusted serial delegation Host (T07).
 *
 * The Host injects authorization, operation resolution/execution, model,
 * #24 budget control, reference resolution, output checks and receipt storage.
 * Model output is data only: it cannot choose identity, grants, prices, bounds,
 * targets, or credentials. Local execution is not a security sandbox.
 */

import { randomUUID } from 'node:crypto'
import { runtimeEntry } from './runtime.mjs'
import { acceptResult } from './acceptance.mjs'
import { runBudgetedCall } from './budget.mjs'
import { createDelegationPolicy } from './policy.mjs'
import { createDelegationRegistry } from './registry.mjs'

const { AgentRunController, executeAgentCompletionTool, executeAgentNodeRuntime } = await import(runtimeEntry)

const SAFE_CODE = /^[A-Z_]{1,80}$/

function fail(code, status, reason, result) {
  const error = new Error('Delegation host denied the call.')
  error.code = code
  if (status === 'blocked' || status === 'failed') error.status = status
  if (typeof reason === 'string' && reason.trim().length > 0) error.reason = reason
  if (result !== undefined) error.result = result
  throw error
}

function safeCode(error, fallback) {
  return typeof error?.code === 'string' && SAFE_CODE.test(error.code) ? error.code : fallback
}

function isPlainObject(value) {
  if (value === null || typeof value !== 'object') return false
  const proto = Object.getPrototypeOf(value)
  return proto === Object.prototype || proto === null
}

function nonNegative(value) {
  return Number.isSafeInteger(value) && value >= 0
}

function positive(value) {
  return Number.isSafeInteger(value) && value > 0
}

function requestKey(context) {
  return JSON.stringify([context.rootRunId, context.parentTaskId, context.requestKey])
}

function identityFor(context, request, override) {
  if (override !== undefined) return structuredClone(override(context, request))
  return {
    role: 'reviewer',
    task_id: context.rootRunId,
    node_id: context.parentTaskId,
    child_task_id: request.child_task_id,
    attempt_id: request.attempt_id,
  }
}

function validateLimits(value) {
  return isPlainObject(value)
    && positive(value.timeout_ms)
    && nonNegative(value.max_tokens)
    && nonNegative(value.max_cost_micros)
}

function usageTotals(usage) {
  if (!isPlainObject(usage) || !nonNegative(usage.total_tokens) || !nonNegative(usage.cost_micros)) {
    fail('BUDGET_UNVERIFIABLE')
  }
  return { tokens: usage.total_tokens, cost: usage.cost_micros }
}

export function createDelegationHost(options) {
  if (!isPlainObject(options)) fail('INVALID_HOST')
  const {
    control,
    parent,
    role,
    operations,
    currentGrant,
    resolveOperation,
    executeOperation,
    callModel,
    inputTokensBound,
    modelCostBoundMicros,
    remainingBudget,
    resolveRef,
    validateOutput,
    saveReceipt,
    identity,
    signal,
    maxIterations = 16,
    onEvent,
  } = options
  for (const value of [control, resolveOperation, executeOperation, callModel, inputTokensBound, modelCostBoundMicros, remainingBudget, resolveRef, validateOutput, saveReceipt]) {
    if (typeof value !== 'function') fail('INVALID_HOST')
  }
  if (
    !positive(maxIterations)
    || (onEvent !== undefined && typeof onEvent !== 'function')
    || (identity !== undefined && typeof identity !== 'function')
    || (signal !== undefined && !(signal instanceof AbortSignal))
  ) {
    fail('INVALID_HOST')
  }
  const registry = options.registry ?? createDelegationRegistry()
  const receipts = new Map()
  let active = false
  let activeController = null

  const emit = event => {
    if (!onEvent) return
    try { onEvent(Object.freeze({ ...event })) } catch { /* Events never change authorization. */ }
  }
  const grant = typeof currentGrant === 'function' ? currentGrant : () => currentGrant

  return Object.freeze({
    cancel(reason = 'cancelled') {
      if (activeController) activeController.abort(reason)
    },

    async delegate(context, request) {
      if (active) fail('DELEGATION_BUSY')
      active = true
      const controller = new AgentRunController({ signal })
      activeController = controller
      const started = Date.now()
      let timer
      const deadline = Symbol('deadline')
      let activeRequest
      const abortCode = () => (controller.signal.reason === deadline ? 'TIMEOUT' : 'CANCELLED')
      let trustedContext
      try {
        trustedContext = Object.freeze({ ...context })
        if (controller.signal.aborted) fail(abortCode())
        const key = requestKey(trustedContext)
        const registration = registry.register(trustedContext, request)
        if (!registration.dispatch) {
          const receipt = receipts.get(key)
          if (!receipt) fail('REPLAY_UNAVAILABLE')
          return structuredClone(receipt)
        }
        const boundRequest = registration.request
        activeRequest = structuredClone(boundRequest)
        emit({ type: 'delegation_registered' })
        let operationSnapshot
        try {
          operationSnapshot = structuredClone(operations)
        } catch {
          fail('INVALID_HOST')
        }
        const policy = createDelegationPolicy({ parent, role, requested: boundRequest.permissions, operations: operationSnapshot })
        const identityValue = identityFor(trustedContext, boundRequest, identity)
        const totals = { tokens: 0, cost: 0 }

        const limitsNow = async () => {
          let parentLimits
          try {
            parentLimits = await remainingBudget(trustedContext, boundRequest)
          } catch {
            fail('BUDGET_UNVERIFIABLE')
          }
          if (!validateLimits(parentLimits)) fail('BUDGET_UNVERIFIABLE')
          const limits = {
            timeout_ms: Math.min(boundRequest.budget.timeout_ms, parentLimits.timeout_ms),
            max_tokens: boundRequest.budget.max_tokens,
            max_cost_micros: boundRequest.budget.max_cost_micros,
          }
          const elapsed = Date.now() - started
          if (elapsed >= limits.timeout_ms) fail('TIMEOUT')
          return {
            ...limits,
            parent_tokens: parentLimits.max_tokens,
            parent_cost: parentLimits.max_cost_micros,
            remaining_ms: limits.timeout_ms - elapsed,
          }
        }
        const initial = await limitsNow()
        timer = setTimeout(() => {
          controller.abort(deadline)
        }, Math.min(initial.remaining_ms, 2147483647))

        const remaining = async () => {
          const limits = await limitsNow()
          return {
            ...limits,
            tokens: Math.min(limits.max_tokens - totals.tokens, limits.parent_tokens),
            cost: Math.min(limits.max_cost_micros - totals.cost, limits.parent_cost),
          }
        }
        const account = usage => {
          const delta = usageTotals(usage)
          totals.tokens += delta.tokens
          totals.cost += delta.cost
          if (totals.tokens > initial.max_tokens || totals.cost > initial.max_cost_micros) fail('BUDGET_EXHAUSTED')
        }
        const checkCancellation = () => {
          if (controller.signal.aborted) fail(abortCode())
        }
        const recordUsage = usage => {
          const delta = usageTotals(usage)
          totals.tokens += delta.tokens
          totals.cost += delta.cost
        }
        const budgeted = async (reservation, invoke) => {
          let usage
          let outcome
          try {
            outcome = await runBudgetedCall({
              control,
              reservation,
              signal: controller.signal,
              invoke: async args => {
                const response = await invoke(args)
                usage = response?.usage
                return response
              },
            })
          } catch (error) {
            // The adapter already settled real usage; retain it even on local failure.
            if (usage !== undefined) {
              try { recordUsage(usage) } catch { /* Preserve the original stable error. */ }
            }
            throw error
          }
          checkCancellation()
          if (!outcome.dispatch) return outcome
          account(usage)
          return outcome
        }

        const model = async messages => {
          checkCancellation()
          const available = await remaining()
          let inputBound
          try {
            inputBound = await inputTokensBound(messages, boundRequest)
          } catch {
            fail('BUDGET_UNVERIFIABLE')
          }
          if (!nonNegative(inputBound) || inputBound > available.tokens) fail('BUDGET_UNVERIFIABLE')
          let costBound
          try {
            costBound = await modelCostBoundMicros({
              messages: structuredClone(messages),
              request: boundRequest,
              identity: structuredClone(identityValue),
            })
          } catch {
            fail('BUDGET_UNVERIFIABLE')
          }
          checkCancellation()
          if (!nonNegative(costBound)) fail('BUDGET_UNVERIFIABLE')
          if (costBound > available.cost) fail('BUDGET_EXHAUSTED')
          let modelCap
          const outcome = await budgeted({
            call_id: randomUUID(),
            identity: identityValue,
            kind: 'model',
            name: 'completion',
            input_tokens_bound: inputBound,
          }, args => {
            checkCancellation()
            modelCap = args.maxTokens
            if (inputBound + modelCap > available.tokens) fail('BUDGET_EXHAUSTED')
            return callModel({
              messages: structuredClone(messages),
              maxTokens: args.maxTokens,
              signal: args.signal,
              identity: structuredClone(identityValue),
              tools: structuredClone(options.tools ?? []),
            })
          })
          if (!outcome.dispatch || modelCap === undefined) fail('MODEL_REPLAY')
          emit({ type: 'model_call' })
          return outcome.value
        }

        const resolveAuthorized = async (name, args) => {
          const resolved = await resolveOperation({ name, args: structuredClone(args), request: boundRequest, identity: identityValue })
          if (!isPlainObject(resolved) || typeof resolved.name !== 'string') fail('PERMISSION_DENIED')
          policy.authorize({ name: resolved.name, ...(resolved.target === undefined ? {} : { target: resolved.target }) }, grant())
          return resolved
        }

        let submitted
        const dispatchTool = async (toolCall, args) => {
          checkCancellation()
          const name = toolCall.function.name
          if (name === 'complete') {
            const outcome = await budgeted({
              call_id: randomUUID(), identity: identityValue, kind: 'tool', name, cost_bound_micros: 0,
            }, async () => {
              checkCancellation()
              return { value: executeAgentCompletionTool(args), usage: { total_tokens: 0, cost_micros: 0 } }
            })
            if (!outcome.dispatch || typeof outcome.value !== 'string') fail('TOOL_REPLAY')
            return outcome.value
          }

          const resolved = await resolveAuthorized(name, args)
          if (!nonNegative(resolved.costBoundMicros)) fail('BUDGET_UNVERIFIABLE')
          const available = await remaining()
          if (resolved.costBoundMicros > available.cost) fail('BUDGET_EXHAUSTED')
          const outcome = await budgeted({
            call_id: randomUUID(),
            identity: identityValue,
            kind: 'tool',
            name: resolved.name,
            cost_bound_micros: resolved.costBoundMicros,
          }, async argsToInvoke => {
            const current = await resolveAuthorized(name, args)
            if (current.name !== resolved.name || current.target !== resolved.target || current.costBoundMicros !== resolved.costBoundMicros) {
              fail('OPERATION_CHANGED')
            }
            checkCancellation()
            if (operationSnapshot[current.name]?.tool === 'delegation.submit') {
              if (submitted !== undefined) fail('DUPLICATE_SUBMIT')
              const keys = isPlainObject(args) ? Reflect.ownKeys(args) : []
              if (!keys.length || !keys.every(key => ['result', 'evidence_refs', 'output_refs'].includes(key))
                || !Object.hasOwn(args, 'result') || !Array.isArray(args.evidence_refs) || args.evidence_refs.length === 0
                || !Object.hasOwn(args, 'output_refs') || !Array.isArray(args.output_refs)) {
                fail('INVALID_SUBMIT')
              }
              submitted = structuredClone(args)
              return { value: { success: true }, usage: { total_tokens: 0, cost_micros: 0 } }
            }
            return executeOperation({
              name: current.name,
              target: current.target,
              args: structuredClone(args),
              request: boundRequest,
              identity: structuredClone(identityValue),
              signal: argsToInvoke.signal,
            })
          })
          if (!outcome.dispatch) fail('TOOL_REPLAY')
          emit({ type: 'tool_call', name: resolved.name })
          return JSON.stringify(outcome.value ?? null)
        }

        const execution = await executeAgentNodeRuntime({
          controller,
          signal: controller.signal,
          maxIterations,
          messages: [
            { role: 'system', content: 'Complete the delegated task with approved tools. Submit structured output before calling complete.' },
            { role: 'user', content: JSON.stringify(boundRequest) },
          ],
          callModel: model,
          dispatchTool,
        })
        checkCancellation()
        if (!execution.success || execution.status !== 'done' || execution.completionGaps?.length) {
          const reason = execution.completion?.blocker?.trim()
            || execution.completionGaps?.join(', ') || 'DELEGATION_NOT_DONE'
          fail('DELEGATION_NOT_DONE', execution.status === 'blocked' ? 'blocked' : 'failed', reason)
        }
        if (!submitted) fail('RESULT_MISSING')
        const result = {
          kind: 'delegation_result',
          version: '1.0',
          root_run_id: boundRequest.root_run_id,
          parent_task_id: boundRequest.parent_task_id,
          child_task_id: boundRequest.child_task_id,
          attempt_id: boundRequest.attempt_id,
          status: 'completed',
          result: submitted.result,
          evidence_refs: submitted.evidence_refs,
          output_refs: submitted.output_refs,
        }
        const receipt = await acceptResult({
          request: boundRequest,
          result,
          resolveRef,
          validateOutput,
          saveReceipt,
          signal: controller.signal,
        })
        // A successful saveReceipt is final acceptance, even if cancelled during the save.
        receipts.set(key, structuredClone(receipt))
        try { registry.settle?.(trustedContext, activeRequest, 'accepted') } catch {
          // A custom registry cannot roll back an already persisted receipt.
          emit({ type: 'registry_error', code: 'REGISTRY_SETTLEMENT_FAILED' })
        }
        emit({ type: 'delegation_accepted' })
        return structuredClone(receipt)
      } catch (error) {
        const code = controller.signal.aborted ? abortCode() : safeCode(error, 'DELEGATION_FAILED')
        if (activeRequest) {
          try { registry.settle?.(trustedContext, activeRequest, 'failed') } catch {
            emit({ type: 'registry_error', code: 'REGISTRY_SETTLEMENT_FAILED' })
          }
        }
        emit({ type: 'delegation_denied', code })
        if (!activeRequest || controller.signal.aborted) fail(code)
        const status = error?.status ?? (code === 'CALL_FAILED' ? 'failed' : undefined)
        if (status !== 'blocked' && status !== 'failed') fail(code)
        const reason = typeof error.reason === 'string' && error.reason.trim() ? error.reason : code
        const { root_run_id, parent_task_id, child_task_id, attempt_id } = activeRequest
        fail(code, status, reason, Object.freeze({
          kind: 'delegation_result',
          version: '1.0',
          root_run_id, parent_task_id, child_task_id, attempt_id,
          status, reason, evidence_refs: [], output_refs: [],
        }))
      } finally {
        if (timer) clearTimeout(timer)
        if (!controller.signal.aborted) controller.abort('host_cleanup')
        activeController = null
        active = false
      }
    },
  })
}
