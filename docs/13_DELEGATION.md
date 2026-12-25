# Generic serial delegation

This directory adds a transport-independent parent/child delegation slice to the
Conexus integration. It is intentionally small: a versioned JSON contract,
in-memory registration, Host authorization, a serial budget adapter, acceptance,
and a Host orchestrator. It does not add financial roles or a frontend.

## Public API

- `createDelegationRegistry({ maxDepth, maxChildren })` registers
  `{ rootRunId, parentTaskId, parentStatus, requestKey }` with a
  `delegation_request`. Equal retries return `{ dispatch: false }`; conflicting
  retries and invalid parent chains fail with stable error codes.
- `createDelegationPolicy({ parent, role, requested, operations })` creates a
  synchronous `authorize({ name, target }, currentGrant)` gate. Permissions use
  the protocol shape `{ tools, write_scopes, allow_execution }`. Tool and scope
  IDs are exact logical IDs, not paths or prefixes.
- `runBudgetedCall({ control, reservation, invoke, signal })` serializes
  `reserve`, `dispatch`, and `settle` through the trusted #24 control boundary.
  It returns `{ dispatch: true, value }`, or `{ dispatch: false }` for a replay.
- `acceptResult({ request, result, resolveRef, validateOutput, saveReceipt, signal })`
  validates both protocol documents, identity, completed status, every pinned
  source/data/evidence/output Buffer, trusted output checks, and durable receipt
  persistence. `saveReceipt` must return exactly `true`.
- `createDelegationHost(options)` returns `{ delegate(context, request), cancel() }`.
  The Host injects `control`, `parent`, `role`, `operations`, `currentGrant`,
  `resolveOperation`, `executeOperation`, `callModel`, `inputTokensBound`,
  `modelCostBoundMicros`, `remainingBudget`, `resolveRef`, `validateOutput`, and
  `saveReceipt`. `modelCostBoundMicros({ messages, request, identity })` must return
  a trusted non-negative upper bound before any model call; exceeding the current
  remaining cost denies before dispatch. Remaining token/cost capacity is the
  minimum of the request limit minus accumulated real usage and the parent's
  current remaining budget. Optional
  inputs are `registry`, `identity`, `tools`, `maxIterations`, `signal`, and
  `onEvent`.

A successful `delegate` returns an independent copy of the accepted receipt.
Retrying the same registry key returns another copy of that stored receipt without
another execution, so caller mutation cannot alter the replay. Only one
delegation may be active per Host.

The demo's `submit_result` operation maps to the canonical `delegation.submit`
tool. Exactly one submission may contain only `result`, `evidence_refs`, and
`output_refs`. Both reference fields must be arrays; `output_refs` is required by
the protocol even when empty, so pass `output_refs: []` explicitly when there are
no output artifacts. Missing or non-array fields fail with `INVALID_SUBMIT`.
Protocol status and other fields are forged by the model and rejected. The real
core `complete` tool is budgeted separately and must end with no completion gaps
before acceptance.

## Offline demo

From the repository root, build the checked-in runtime and run the delegation
tests before the standalone demo:

```sh
python scripts/build_conexus_runtime.py
node --test "tests/delegation/*.test.mjs"
python -m pytest tests/delegation
node examples/conexus/delegation/demo.mjs
```

The demo uses the real `AgentRunController` and `executeAgentNodeRuntime` from
`build/conexus/packages/runtime-core/dist/index.js`, a scripted trusted model, a
mock #24 control ledger, and frozen in-memory reference samples. Tests can import
`createDelegationDemo()` from the same file. No network, credentials, or external
services are used.

## Trust and integration boundary

The trusted Host owns root/task ledger binding, current user authorization,
canonical operation and resource resolution, file-path handling, model/pricing
configuration, credentials, and receipt persistence. Model output is untrusted
data. It cannot select identity, grants, prices, bounds, targets, or secrets.
Every tool is resolved and authorized again immediately before execution.
Parent approval is bound by the trusted Host configuration, never selected by the
model. Registry entries and receipts are in memory for one Host instance; restarting
the process does not restore them. This standalone integration has no UI and no
automatic wiring into an application.

The #24 contribution is the existing control contract and accounting semantics:
conservative reservation, idempotent replay, explicit dispatch, and one durable
settlement carrying real usage. This implementation does not create another
ledger and does not infer zero usage from failures. Upstream dependencies are
the checked-in Conexus runtime core, its `AgentRunController` and Agent node
executor, Node.js, and the Ajv 2020 package already used by the repository.

**Local execution is not a security sandbox.** These checks are an application
authorization boundary for trusted Host callbacks, not an OS isolation boundary.

## Error codes

Common stable codes include `INVALID_REQUEST`, `INVALID_RESULT`,
`IDENTITY_MISMATCH`, `STATUS_NOT_COMPLETED`, `REFERENCE_UNRESOLVED`,
`REFERENCE_DIGEST_MISMATCH`, `OUTPUT_INVALID`, `RECEIPT_REJECTED`,
`PERMISSION_DENIED`, `BUDGET_UNVERIFIABLE`, `BUDGET_EXHAUSTED`, `CANCELLED`,
`DELEGATION_BUSY`, `DELEGATION_NOT_DONE`, `RESULT_MISSING`, `REPLAY_UNAVAILABLE`,
`OPERATION_CHANGED`, `INVALID_SUBMIT`, `DUPLICATE_SUBMIT`, and `SETTLEMENT_FAILED`. Control-layer codes are preserved
when stable. Error messages and events are static or code-only and never echo
requests, reference bytes, model output, credentials, or provider messages.
