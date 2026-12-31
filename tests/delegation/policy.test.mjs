import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createDelegationPolicy } from '../../integrations/conexus/delegation/policy.mjs'

const MARKER = 'SECRET_MARKER_123'

function permissions(overrides = {}) {
  return {
    tools: ['alphalab.read'],
    write_scopes: [],
    allow_execution: false,
    ...overrides,
  }
}

function full() {
  return permissions({
    tools: ['alphalab.read', 'alphalab.report', 'alphalab.apply'],
    write_scopes: ['report.summary', 'report.draft'],
    allow_execution: true,
  })
}

function readOnly() {
  return permissions({ tools: ['alphalab.read'] })
}

function operations() {
  return {
    read_summary: { tool: 'alphalab.read', write: false, execute: false },
    write_summary: { tool: 'alphalab.report', write: true, execute: false },
    apply_and_write: { tool: 'alphalab.apply', write: true, execute: true },
    compute: { tool: 'alphalab.apply', write: false, execute: true },
  }
}

function options(overrides = {}) {
  return {
    parent: full(),
    role: full(),
    requested: full(),
    operations: operations(),
    ...overrides,
  }
}

function assertDenied(fn) {
  assert.throws(fn, error => {
    assert.equal(error.code, 'PERMISSION_DENIED')
    assert.equal(typeof error.message, 'string')
    assert.ok(error.message.length > 0)
    assert.ok(!error.message.includes(MARKER))
    return true
  })
}

test('read-only role allows canonical reads and denies unregistered built-ins edit/create/Shell', () => {
  const policy = createDelegationPolicy(options({ role: readOnly(), requested: readOnly() }))
  assert.equal(policy.authorize({ name: 'read_summary' }, readOnly()), true)
  assert.equal(policy.authorize({ name: 'read_summary', target: 'report.summary' }, readOnly()), true)
  for (const name of ['edit', 'create', 'Shell', 'shell', 'use', 'delegate', 'unknown_op']) {
    assertDenied(() => policy.authorize({ name }, full()))
  }
})

test('creation rejects requested permissions beyond parent or role', () => {
  assertDenied(() => createDelegationPolicy(options({ role: readOnly(), requested: full() })))
  assertDenied(() => createDelegationPolicy(options({ parent: readOnly(), requested: full() })))
  assertDenied(() => createDelegationPolicy(options({
    requested: permissions({ write_scopes: ['report.extra'] }),
  })))
  assertDenied(() => createDelegationPolicy(options({
    role: permissions({ allow_execution: false }),
    requested: permissions({ allow_execution: true }),
  })))
  assertDenied(() => createDelegationPolicy(options({
    parent: permissions({ allow_execution: false }),
    requested: permissions({ allow_execution: true }),
  })))
  assertDenied(() => createDelegationPolicy(options({
    parent: permissions({ tools: ['alphalab.read'], write_scopes: ['report.summary'] }),
    requested: permissions({ write_scopes: ['report.draft'] }),
  })))
})

test('creation strictly checks fields, types, and logical IDs', () => {
  const badOptions = [
    null,
    [],
    { ...options(), extra: true },
    options({ parent: undefined }),
    options({ requested: { tools: [] } }),
    options({ role: { ...full(), extra: 1 } }),
    options({ parent: permissions({ tools: 'alphalab.read' }) }),
    options({ parent: permissions({ allow_execution: 'true' }) }),
    options({ parent: permissions({ tools: ['alphalab.read/*'] }) }),
    options({ parent: permissions({ tools: ['../alphalab.read'] }) }),
    options({ parent: permissions({ write_scopes: ['report..summary'] }) }),
    options({ parent: permissions({ write_scopes: ['report.*'] }) }),
    options({ parent: permissions({ write_scopes: [''] }) }),
    options({ parent: permissions({ tools: ['.alphalab'] }) }),
    options({ parent: permissions({ tools: ['alphalab.read\n'] }) }),
    options({ operations: [] }),
    options({ operations: { read_summary: { tool: 'alphalab.read', write: false } } }),
    options({ operations: { read_summary: { tool: 'alphalab.read', write: false, execute: false, extra: 1 } } }),
    options({ operations: { read_summary: { tool: 'alphalab.read/*', write: false, execute: false } } }),
    options({ operations: { 'read/summary': { tool: 'alphalab.read', write: false, execute: false } } }),
    options({ operations: { '*': { tool: 'alphalab.read', write: false, execute: false } } }),
  ]
  for (const candidate of badOptions) {
    assertDenied(() => createDelegationPolicy(candidate))
  }
})

test('currentGrant revocation and restoration are evaluated on every call', () => {
  const policy = createDelegationPolicy(options())
  assert.equal(policy.authorize({ name: 'read_summary' }, full()), true)
  assert.equal(policy.authorize({ name: 'write_summary', target: 'report.summary' }, full()), true)
  assert.equal(policy.authorize({ name: 'apply_and_write', target: 'report.draft' }, full()), true)
  assert.equal(policy.authorize({ name: 'compute' }, full()), true)

  const revoked = permissions({ tools: ['alphalab.read'] })
  assert.equal(policy.authorize({ name: 'read_summary' }, revoked), true)
  assertDenied(() => policy.authorize({ name: 'write_summary', target: 'report.summary' }, revoked))
  assertDenied(() => policy.authorize({ name: 'apply_and_write', target: 'report.summary' }, revoked))
  assertDenied(() => policy.authorize({ name: 'compute' }, revoked))

  assertDenied(() => policy.authorize({ name: 'read_summary' }, permissions({ tools: [] })))
  assert.equal(policy.authorize({ name: 'apply_and_write', target: 'report.summary' }, full()), true)
})

test('missing or malformed currentGrant is always denied', () => {
  const policy = createDelegationPolicy(options())
  const call = { name: 'read_summary' }
  assertDenied(() => policy.authorize(call))
  assertDenied(() => policy.authorize(call, undefined))
  assertDenied(() => policy.authorize(call, null))
  assertDenied(() => policy.authorize(call, {}))
  assertDenied(() => policy.authorize(call, []))
  assertDenied(() => policy.authorize(call, { ...full(), extra: true }))
  assertDenied(() => policy.authorize(call, permissions({ tools: [MARKER] })))
})

test('operation aliases resolve only to registered canonical tool names', () => {
  const ops = {
    ...operations(),
    read_alias: { tool: 'alphalab.read', write: false, execute: false },
    hidden_alias: { tool: 'alphalab.other', write: false, execute: false },
  }
  const policy = createDelegationPolicy(options({ operations: ops }))
  assert.equal(policy.authorize({ name: 'read_alias' }, full()), true)
  assertDenied(() => policy.authorize({ name: 'hidden_alias' }, full()))
  assertDenied(() => policy.authorize({ name: 'alphalab.read' }, full()))
})

test('combined write and execute requires tool, exact write scope, and execution flag', () => {
  const policy = createDelegationPolicy(options())
  assert.equal(policy.authorize({ name: 'apply_and_write', target: 'report.summary' }, full()), true)
  assert.equal(policy.authorize({ name: 'compute' }, full()), true)

  assertDenied(() => policy.authorize({ name: 'apply_and_write', target: 'report.summary' }, permissions({
    ...full(),
    allow_execution: false,
  })))
  assertDenied(() => policy.authorize({ name: 'apply_and_write', target: 'report.summary' }, permissions({
    ...full(),
    write_scopes: [],
  })))
  assertDenied(() => policy.authorize({ name: 'apply_and_write' }, full()))
  assertDenied(() => policy.authorize({ name: 'compute' }, permissions({ ...full(), allow_execution: false })))

  const noExecRequested = createDelegationPolicy(options({
    requested: permissions({ ...full(), allow_execution: false }),
  }))
  assertDenied(() => noExecRequested.authorize({ name: 'apply_and_write', target: 'report.summary' }, full()))
  assertDenied(() => noExecRequested.authorize({ name: 'compute' }, full()))

  const noWriteRequested = createDelegationPolicy(options({
    requested: permissions({ ...full(), write_scopes: [] }),
  }))
  assertDenied(() => noWriteRequested.authorize({ name: 'apply_and_write', target: 'report.summary' }, full()))
})

test('scope confusion, wildcards, paths and prefix matching are rejected', () => {
  const ops = {
    ...operations(),
    admin_alias: { tool: 'alphalab.read.admin', write: false, execute: false },
  }
  const policy = createDelegationPolicy(options({
    parent: permissions({ tools: ['alphalab.read', 'alphalab.report'], write_scopes: ['report.summary'] }),
    role: permissions({ tools: ['alphalab.read', 'alphalab.report'], write_scopes: ['report.summary'] }),
    requested: permissions({ tools: ['alphalab.read', 'alphalab.report'], write_scopes: ['report.summary'] }),
    operations: ops,
  }))
  const grant = permissions({ tools: ['alphalab.read', 'alphalab.report'], write_scopes: ['report.summary'] })
  assert.equal(policy.authorize({ name: 'write_summary', target: 'report.summary' }, grant), true)
  for (const target of [
    'report',
    'report.summary.draft',
    'report.summary/secret',
    'report..summary',
    'REPORT.SUMMARY',
    'report.*',
    '*',
    '../secret',
    'report.summary ',
    'report.summary\n',
  ]) {
    assertDenied(() => policy.authorize({ name: 'write_summary', target }, grant))
  }
  assertDenied(() => policy.authorize({ name: 'admin_alias' }, grant))
  assertDenied(() => policy.authorize({ name: 'write_summary', target: MARKER }, grant))
})

test('prototype inheritance is never accepted as configuration or authorization', () => {
  const inheritedOperations = Object.create(operations())
  inheritedOperations.own_read = { tool: 'alphalab.read', write: false, execute: false }
  assertDenied(() => createDelegationPolicy(options({ operations: inheritedOperations })))
  const ownOnly = createDelegationPolicy(options({
    operations: { own_read: { tool: 'alphalab.read', write: false, execute: false } },
  }))
  assert.equal(ownOnly.authorize({ name: 'own_read' }, full()), true)
  assertDenied(() => ownOnly.authorize({ name: 'read_summary' }, full()))

  const inheritedGrant = Object.create(full())
  assertDenied(() => createDelegationPolicy(options({ parent: inheritedGrant })))
  const policy = createDelegationPolicy(options())
  assertDenied(() => policy.authorize({ name: 'read_summary' }, inheritedGrant))

  const inheritedCall = Object.create({ name: 'read_summary' })
  assertDenied(() => policy.authorize(inheritedCall, full()))
  for (const name of ['__proto__', 'constructor', 'toString', 'hasOwnProperty']) {
    assertDenied(() => policy.authorize({ name }, full()))
  }

  const protoKeyOps = JSON.parse('{"__proto__":{"tool":"alphalab.read","write":false,"execute":false}}')
  createDelegationPolicy(options({ operations: protoKeyOps }))
  assert.equal(Object.hasOwn(Object.prototype, 'polluted'), false)
})

test('malicious call parameters are denied with sanitized errors', () => {
  const policy = createDelegationPolicy(options())
  const badCalls = [
    null,
    [],
    'read_summary',
    {},
    { name: 'read_summary', extra: true },
    { name: 'read_summary', target: undefined },
    { name: '', target: 'report.summary' },
    { name: 'read/summary' },
    { name: 'read*' },
    { name: 123 },
    { name: 'read_summary', target: '../secret' },
    { name: 'read_summary', target: 'report.*' },
    { name: 'read_summary', target: 'report..summary' },
    { name: 'read_summary', target: `../${MARKER}` },
    { name: 'read_summary', target: 42 },
  ]
  for (const call of badCalls) {
    assertDenied(() => policy.authorize(call, full()))
  }
})

test('configuration copies prevent post-creation tampering in both directions', () => {
  const parent = full()
  const role = full()
  const requested = full()
  const ops = operations()
  const policy = createDelegationPolicy({ parent, role, requested, operations: ops })

  parent.tools.length = 0
  parent.write_scopes.length = 0
  parent.allow_execution = false
  role.tools.length = 0
  requested.tools.length = 0
  requested.allow_execution = false
  ops.read_summary.tool = MARKER
  ops.write_summary.write = false
  delete ops.apply_and_write
  assert.equal(policy.authorize({ name: 'read_summary' }, full()), true)
  assert.equal(policy.authorize({ name: 'write_summary', target: 'report.summary' }, full()), true)
  assert.equal(policy.authorize({ name: 'apply_and_write', target: 'report.draft' }, full()), true)

  const restrictiveParent = permissions()
  const restrictiveRole = permissions()
  const restrictiveRequested = permissions()
  const restrictiveOps = { read_summary: { tool: 'alphalab.read', write: false, execute: false } }
  const restrictive = createDelegationPolicy({
    parent: restrictiveParent,
    role: restrictiveRole,
    requested: restrictiveRequested,
    operations: restrictiveOps,
  })
  restrictiveParent.tools.push('alphalab.report')
  restrictiveRole.write_scopes.push('report.summary')
  restrictiveRequested.allow_execution = true
  restrictiveOps.write_summary = { tool: 'alphalab.report', write: true, execute: false }
  assertDenied(() => restrictive.authorize({ name: 'write_summary', target: 'report.summary' }, full()))
})
