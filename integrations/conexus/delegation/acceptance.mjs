/*
 * Serial acceptance boundary for generic delegation results (T06).
 *
 * The Host supplies trusted reference resolution, business/schema checks and
 * durable receipt persistence. This module verifies frozen reference bytes and
 * their SHA-256 pins before those checks; it never treats a validation claim or
 * a saved-file promise as acceptance without an explicit true result.
 */

import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../../../build/conexus/package.json', import.meta.url))
const Ajv2020 = require('ajv/dist/2020')
const protocol = JSON.parse(readFileSync(new URL('./protocol.v1.json', import.meta.url), 'utf8'))
const validateProtocol = new Ajv2020({ strict: true }).compile(protocol)
const IDENTITY_FIELDS = ['root_run_id', 'parent_task_id', 'child_task_id', 'attempt_id']

function fail(code) {
  const error = new Error('Delegation result acceptance denied.')
  error.code = code
  throw error
}

function isAborted(signal) {
  return signal !== undefined && signal.aborted === true
}

function checkSignal(signal) {
  if (isAborted(signal)) fail('CANCELLED')
}

function snapshot(value, code) {
  try {
    return structuredClone(value)
  } catch {
    fail(code)
  }
}

function digest(value) {
  return createHash('sha256').update(JSON.stringify(value)).digest('hex')
}

async function verifyReferences(refs, kind, request, resolveRef, verified, signal) {
  for (const ref of refs) {
    checkSignal(signal)
    let bytes
    try {
      bytes = await resolveRef(structuredClone(ref), kind, structuredClone(request))
    } catch {
      fail('REFERENCE_UNRESOLVED')
    }
    checkSignal(signal)
    if (!Buffer.isBuffer(bytes)) fail('REFERENCE_UNRESOLVED')
    const actual = createHash('sha256').update(bytes).digest('hex')
    if (actual !== ref.sha256) fail('REFERENCE_DIGEST_MISMATCH')
    verified.push({ kind, id: ref.id, sha256: actual, bytes })
  }
}

export async function acceptResult({
  request,
  result,
  resolveRef,
  validateOutput,
  saveReceipt,
  signal,
}) {
  if (
    typeof resolveRef !== 'function'
    || typeof validateOutput !== 'function'
    || typeof saveReceipt !== 'function'
    || (signal !== undefined && (signal === null || typeof signal !== 'object' || typeof signal.aborted !== 'boolean'))
  ) {
    fail('ACCEPTANCE_UNVERIFIABLE')
  }
  const frozenRequest = snapshot(request, 'INVALID_REQUEST')
  const frozenResult = snapshot(result, 'INVALID_RESULT')
  checkSignal(signal)
  if (!validateProtocol(frozenRequest) || frozenRequest.kind !== 'delegation_request') fail('INVALID_REQUEST')
  if (!validateProtocol(frozenResult) || frozenResult.kind !== 'delegation_result') fail('INVALID_RESULT')
  if (frozenResult.status !== 'completed') fail('STATUS_NOT_COMPLETED')
  for (const field of IDENTITY_FIELDS) {
    if (frozenRequest[field] !== frozenResult[field]) fail('IDENTITY_MISMATCH')
  }

  const verified = []
  await verifyReferences(frozenRequest.source_refs, 'source', frozenRequest, resolveRef, verified, signal)
  await verifyReferences(frozenRequest.data_refs, 'data', frozenRequest, resolveRef, verified, signal)
  await verifyReferences(frozenResult.evidence_refs, 'evidence', frozenRequest, resolveRef, verified, signal)
  await verifyReferences(frozenResult.output_refs, 'output', frozenRequest, resolveRef, verified, signal)
  checkSignal(signal)

  let valid
  try {
    valid = await validateOutput(frozenRequest, frozenResult, verified)
  } catch {
    fail('OUTPUT_INVALID')
  }
  checkSignal(signal)
  if (valid !== true) fail('OUTPUT_INVALID')

  const receipt = Object.freeze({
    status: 'accepted',
    identity: Object.freeze(Object.fromEntries(IDENTITY_FIELDS.map(field => [field, frozenRequest[field]]))),
    result_sha256: digest(frozenResult),
    reference_sha256: verified.map(({ kind, id, sha256 }) => ({ kind, id, sha256 })),
  })
  let saved
  try {
    saved = await saveReceipt(structuredClone(receipt))
  } catch {
    fail('RECEIPT_REJECTED')
  }
  checkSignal(signal)
  if (saved !== true) fail('RECEIPT_REJECTED')
  return receipt
}
