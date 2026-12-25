import { createHash } from 'node:crypto'
import { pathToFileURL } from 'node:url'
import { createDelegationHost } from '../../../integrations/conexus/delegation/host.mjs'

const sha = bytes => createHash('sha256').update(bytes).digest('hex')

function toolCall(id, name, args) {
  return { id, type: 'function', function: { name, arguments: JSON.stringify(args) } }
}

function mockControl() {
  const requests = new Map()
  const events = []
  const control = async (operation, args) => {
    events.push({ operation, call_id: args.call_id, outcome: args.outcome })
    if (operation === 'reserve') {
      const old = requests.get(args.call_id)
      if (old) return { ...old, dispatch: false }
      const row = {
        call_id: args.call_id,
        identity: args.identity,
        kind: args.kind,
        name: args.name,
        input_tokens_bound: args.input_tokens_bound ?? 0,
        max_output_tokens: args.kind === 'model' ? 64 : 0,
        cost_bound_micros: args.cost_bound_micros ?? 0,
        dispatch: true,
      }
      requests.set(args.call_id, row)
      return { ...row }
    }
    const row = requests.get(args.call_id)
    if (!row) throw Object.assign(new Error('Unknown call.'), { code: 'TASK_MISMATCH' })
    if (operation === 'dispatch') return { dispatched: true }
    if (operation === 'settle') return { ...row, outcome: args.outcome, usage: args.usage }
    throw Object.assign(new Error('Unknown operation.'), { code: 'INVALID_STATE' })
  }
  return { control, requests, events }
}

export function createDelegationDemo(overrides = {}) {
  const ledger = mockControl()
  const artifacts = new Map([
    ['source-1', Buffer.from('frozen source sample')],
    ['data-1', Buffer.from('{"rows":2}')],
    ['evidence-1', Buffer.from('row count verified against frozen data')],
    ['output-1', Buffer.from('{"rows":2}')],
  ])
  const ref = id => ({ id, sha256: sha(artifacts.get(id)) })
  const context = { rootRunId: 'demo-root', parentTaskId: 'demo-parent', parentStatus: 'running', requestKey: 'demo-key' }
  const request = {
    kind: 'delegation_request',
    version: '1.0',
    root_run_id: 'demo-root',
    parent_task_id: 'demo-parent',
    child_task_id: 'demo-child',
    attempt_id: 'demo-attempt',
    role: 'counter',
    requirements: ['Count rows in the frozen data.'],
    inputs: { data_id: 'data-1' },
    source_refs: [ref('source-1')],
    data_refs: [ref('data-1')],
    output_schema_id: 'count.v1',
    completion_criteria: ['result.rows equals 2 and evidence is pinned.'],
    permissions: { tools: ['delegation.count', 'delegation.submit'], write_scopes: [], allow_execution: false },
    budget: { timeout_ms: 5000, max_tokens: 1000, max_cost_micros: 1000 },
  }
  const receipts = []
  const events = []
  let turn = 0
  const defaults = {
    control: ledger.control,
    parent: request.permissions,
    role: request.permissions,
    operations: {
      count_rows: { tool: 'delegation.count', write: false, execute: false },
      submit_result: { tool: 'delegation.submit', write: false, execute: false },
    },
    currentGrant: request.permissions,
    resolveOperation: async ({ name }) => ({
      name,
      costBoundMicros: 0,
    }),
    executeOperation: async () => ({ value: { rows: 2 }, usage: { total_tokens: 0, cost_micros: 0 } }),
    inputTokensBound: async () => 5,
    modelCostBoundMicros: async () => 1,
    remainingBudget: async () => ({ timeout_ms: 5000, max_tokens: 1000, max_cost_micros: 1000 }),
    callModel: async () => {
      turn += 1
      const usage = { input_tokens: 5, output_tokens: 2, total_tokens: 7, cost_micros: 1 }
      if (turn === 1) return { value: { content: null, tool_calls: [toolCall('count-1', 'count_rows', {})] }, usage }
      if (turn === 2) {
        return {
          value: {
            content: null,
            tool_calls: [toolCall('submit-1', 'submit_result', {
              result: { rows: 2 },
              evidence_refs: [ref('evidence-1')],
              output_refs: [ref('output-1')],
            })],
          },
          usage,
        }
      }
      return { value: { content: null, tool_calls: [toolCall('complete-1', 'complete', { status: 'done', summary: 'Counted 2 rows.' })] }, usage }
    },
    resolveRef: async reference => artifacts.get(reference.id),
    validateOutput: async (_request, result, verified) => result.result.rows === 2
      && verified.some(item => item.kind === 'evidence' && item.bytes.toString().includes('verified')),
    saveReceipt: async receipt => { receipts.push(receipt); return true },
    identity: (_context, boundRequest) => ({
      role: 'reviewer', task_id: 'demo-root', node_id: 'demo-parent',
      child_task_id: boundRequest.child_task_id, attempt_id: boundRequest.attempt_id,
    }),
    tools: [],
    onEvent: event => events.push(event),
  }
  const host = createDelegationHost({ ...defaults, ...overrides })
  return { host, context, request, artifacts, ledger, receipts, events }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const demo = createDelegationDemo()
  const receipt = await demo.host.delegate(demo.context, demo.request)
  process.stdout.write(`${JSON.stringify(receipt)}\n`)
}
