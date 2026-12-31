import { readFileSync } from 'node:fs'
import { Ajv2020 } from './runtime.mjs'
import { isDeepStrictEqual } from 'node:util'

const protocol = JSON.parse(readFileSync(new URL('./protocol.v1.json', import.meta.url), 'utf8'))
const validateProtocol = new Ajv2020({ strict: true }).compile(protocol)

function isNonBlankString(value) {
  return typeof value === 'string' && value.trim().length > 0
}

function fail(code, message) {
  const error = new Error(message)
  error.code = code
  throw error
}

function assertContext(context) {
  if (context === null || typeof context !== 'object' || Array.isArray(context)) {
    fail('INVALID_CONTEXT', 'Delegation context must be an object.')
  }
  const { rootRunId, parentTaskId, parentStatus, requestKey } = context
  if (
    !isNonBlankString(rootRunId)
    || !isNonBlankString(parentTaskId)
    || !isNonBlankString(parentStatus)
    || !isNonBlankString(requestKey)
  ) {
    fail('INVALID_CONTEXT', 'Delegation context fields must be non-blank strings.')
  }
  if (parentStatus !== 'running') {
    fail('PARENT_NOT_RUNNING', 'Parent task is not running.')
  }
  return { rootRunId, parentTaskId, requestKey }
}

export function createDelegationRegistry(options = {}) {
  if (options === null || typeof options !== 'object' || Array.isArray(options)) {
    fail('INVALID_LIMIT', 'Delegation limits must be an object.')
  }
  const { maxDepth = 1, maxChildren = 16 } = options
  if (
    !Number.isSafeInteger(maxDepth)
    || maxDepth < 0
    || !Number.isSafeInteger(maxChildren)
    || maxChildren < 0
  ) {
    fail('INVALID_LIMIT', 'Delegation limits must be non-negative safe integers.')
  }

  const entries = new Map()
  const childStatesByRoot = new Map()
  const attemptsByRoot = new Map()
  const roots = new Map()

  return {
    register(context, request) {
      const { rootRunId, parentTaskId, requestKey } = assertContext(context)

      if (
        request === null
        || typeof request !== 'object'
        || Array.isArray(request)
        || request.kind !== 'delegation_request'
        || !validateProtocol(request)
      ) {
        fail('INVALID_REQUEST', 'Delegation request is invalid.')
      }
      if (request.root_run_id !== rootRunId || request.parent_task_id !== parentTaskId) {
        fail('PARENT_MISMATCH', 'Delegation request does not match the parent context.')
      }
      if (request.child_task_id === parentTaskId) {
        fail('INVALID_REQUEST', 'Child task id must differ from parent task id.')
      }

      const snapshot = structuredClone(request)
      const key = JSON.stringify([rootRunId, parentTaskId, requestKey])
      const childStates = childStatesByRoot.get(rootRunId) ?? new Map()
      const childState = childStates.get(snapshot.child_task_id)
      const attempts = attemptsByRoot.get(rootRunId) ?? new Set()
      const existing = entries.get(key)
      if (existing) {
        if (isDeepStrictEqual(existing.request, snapshot)) {
          if (existing.state === 'failed') {
            fail('DUPLICATE_ATTEMPT', 'Attempt id already registered under this root.')
          }
          return { dispatch: false, request: structuredClone(existing.request) }
        }
        if (existing.state !== 'failed' || existing.request.child_task_id !== snapshot.child_task_id) {
          fail('DUPLICATE_CONFLICT', 'Request key already registered with different content.')
        }
      }

      // Only a new attempt of the same immutable task can reuse a child slot.
      if (childState) {
        if (childState.state !== 'failed') {
          fail('DUPLICATE_CHILD_TASK', 'Child task id already registered under this root.')
        }
        if (!isDeepStrictEqual({ ...childState.request, attempt_id: snapshot.attempt_id }, snapshot)) {
          fail('DUPLICATE_CONFLICT', 'Retry changed the registered task.')
        }
      }
      if (attempts.has(snapshot.attempt_id)) {
        fail('DUPLICATE_ATTEMPT', 'Attempt id already registered under this root.')
      }

      let root = roots.get(rootRunId)
      if (root) {
        if (snapshot.child_task_id === root.rootTaskId) {
          fail('INVALID_REQUEST', 'Child task id must not equal the root task id.')
        }
      } else {
        root = { rootTaskId: parentTaskId, depthByTask: new Map([[parentTaskId, 0]]) }
      }
      const parentDepth = root.depthByTask.get(parentTaskId)
      if (parentDepth === undefined) {
        fail('INVALID_PARENT_TASK', 'Parent task is not registered under this root.')
      }
      const childDepth = parentDepth + 1
      if (childDepth > maxDepth) {
        fail('DEPTH_EXCEEDED', 'Delegation depth limit exceeded.')
      }
      if (!childState && childStates.size >= maxChildren) {
        fail('CHILD_LIMIT', 'Cumulative child task limit exceeded for this root.')
      }

      const entry = { request: snapshot, state: 'active' }
      entries.set(key, entry)
      childStates.set(snapshot.child_task_id, entry)
      childStatesByRoot.set(rootRunId, childStates)
      attempts.add(snapshot.attempt_id)
      attemptsByRoot.set(rootRunId, attempts)
      root.depthByTask.set(snapshot.child_task_id, childDepth)
      roots.set(rootRunId, root)

      return { dispatch: true, request: structuredClone(snapshot) }
    },

    settle(context, request, outcome) {
      const { rootRunId, parentTaskId, requestKey } = assertContext(context)
      if (outcome !== 'accepted' && outcome !== 'failed') {
        fail('INVALID_STATE', 'Delegation outcome must be accepted or failed.')
      }
      const key = JSON.stringify([rootRunId, parentTaskId, requestKey])
      const entry = entries.get(key)
      if (!entry || entry.state !== 'active' || !isDeepStrictEqual(entry.request, request)) {
        fail('REPLAY_UNAVAILABLE', 'Delegation request is not active.')
      }
      entry.state = outcome
    },
  }
}
