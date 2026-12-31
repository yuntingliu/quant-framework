/*
 * Independent Host-side delegation authorization policy (T04).
 *
 * Trust boundary: the Host owns call resolution, canonical tool naming,
 * parsing the canonical logical resource ID from the real operation,
 * file-path resolution, and binding currentGrant to the currently effective
 * user authorization. Only Host-trusted operations and currentGrant may be
 * passed here. This module never reads request digests, resolves paths,
 * holds secrets, dispatches work, or provides a sandbox; the Host must
 * enforce a denial before any side effect. Runtime wiring is T07.
 */

const DENIED_CODE = 'PERMISSION_DENIED'
const DENIED_MESSAGE = 'Delegation authorization denied.'
const LOGICAL_ID = /^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$/
const PERMISSION_KEYS = ['allow_execution', 'tools', 'write_scopes']
const OPERATION_KEYS = ['execute', 'tool', 'write']
const POLICY_KEYS = ['operations', 'parent', 'requested', 'role']

function fail() {
  const error = new Error(DENIED_MESSAGE)
  error.code = DENIED_CODE
  throw error
}

function isPlainObject(value) {
  if (value === null || typeof value !== 'object') return false
  const proto = Object.getPrototypeOf(value)
  return proto === Object.prototype || proto === null
}

function hasExactKeys(value, allowed) {
  const keys = Reflect.ownKeys(value)
  return keys.length === allowed.length && keys.every(key => typeof key === 'string' && allowed.includes(key))
}

function isLogicalId(value) {
  return typeof value === 'string' && LOGICAL_ID.test(value)
}

function copyPermissions(value) {
  if (!isPlainObject(value) || !hasExactKeys(value, PERMISSION_KEYS)) fail()
  if (typeof value.allow_execution !== 'boolean') fail()
  if (!Array.isArray(value.tools) || !Array.isArray(value.write_scopes)) fail()
  for (const tool of value.tools) {
    if (!isLogicalId(tool)) fail()
  }
  for (const scope of value.write_scopes) {
    if (!isLogicalId(scope)) fail()
  }
  return {
    tools: new Set(value.tools),
    write_scopes: new Set(value.write_scopes),
    allow_execution: value.allow_execution,
  }
}

function copyOperations(value) {
  if (!isPlainObject(value)) fail()
  const operations = new Map()
  for (const key of Reflect.ownKeys(value)) {
    if (typeof key !== 'string' || !isLogicalId(key)) fail()
    const entry = value[key]
    if (!isPlainObject(entry) || !hasExactKeys(entry, OPERATION_KEYS)) fail()
    if (typeof entry.write !== 'boolean' || typeof entry.execute !== 'boolean' || !isLogicalId(entry.tool)) fail()
    operations.set(key, Object.freeze({ tool: entry.tool, write: entry.write, execute: entry.execute }))
  }
  return operations
}

function isSubset(subset, superset) {
  for (const item of subset) {
    if (!superset.has(item)) return false
  }
  return true
}

function validateCall(call) {
  if (!isPlainObject(call)) fail()
  const keys = Reflect.ownKeys(call)
  if (!keys.every(key => key === 'name' || key === 'target')) fail()
  if (!Object.hasOwn(call, 'name') || !isLogicalId(call.name)) fail()
  const hasTarget = Object.hasOwn(call, 'target')
  if (hasTarget && !isLogicalId(call.target)) fail()
  return { name: call.name, target: hasTarget ? call.target : undefined }
}

export function createDelegationPolicy(options) {
  if (!isPlainObject(options) || !hasExactKeys(options, POLICY_KEYS)) fail()
  const parent = copyPermissions(options.parent)
  const role = copyPermissions(options.role)
  const requested = copyPermissions(options.requested)
  const operations = copyOperations(options.operations)

  if (
    !isSubset(requested.tools, parent.tools)
    || !isSubset(requested.tools, role.tools)
    || !isSubset(requested.write_scopes, parent.write_scopes)
    || !isSubset(requested.write_scopes, role.write_scopes)
    || (requested.allow_execution && !(parent.allow_execution && role.allow_execution))
  ) {
    fail()
  }

  return Object.freeze({
    authorize(call, currentGrant) {
      const { name, target } = validateCall(call)
      const operation = operations.get(name)
      if (operation === undefined) fail()
      if (operation.write && target === undefined) fail()

      const grant = copyPermissions(currentGrant)
      if (!grant.tools.has(operation.tool)) fail()
      if (
        !requested.tools.has(operation.tool)
        || !parent.tools.has(operation.tool)
        || !role.tools.has(operation.tool)
      ) {
        fail()
      }

      if (operation.write) {
        if (
          !grant.write_scopes.has(target)
          || !requested.write_scopes.has(target)
          || !parent.write_scopes.has(target)
          || !role.write_scopes.has(target)
        ) {
          fail()
        }
      }

      if (operation.execute) {
        if (
          !grant.allow_execution
          || !requested.allow_execution
          || !parent.allow_execution
          || !role.allow_execution
        ) {
          fail()
        }
      }

      return true
    },
  })
}
