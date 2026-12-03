# Experiment records and serial execution

## Project deletion and evidence retention

`DELETE /api/strategy/projects/{id}?confirm_delete=true` explicitly confirms
removal of the project, its source versions and associated experiment/trial
records. Without confirmation the endpoint returns 409 without deleting anything.

- Running experiments or queued/running linked or standalone project backtest
  jobs block deletion with 409, identifying the experiment/job and its status.
- Recorded experiments and terminal experiments without backtest evidence may
  be removed with the project. Trials, execution state, candidates and experiment
  records are deleted before the project within one database transaction.
- Source packages referenced by another project's experiment block deletion;
  the response lists the referencing experiment IDs.
- Existing backtest evidence blocks deletion with 409 and lists the backtest
  IDs because an authoritative report-reference index is not yet available.
  This also checks completed job results not yet reconciled into trial records.
  A terminal execution alone therefore does not guarantee deletion is permitted.
- Historical backtest/job records are retained. Conflict or cleanup failure
  rolls back the repository transaction; shared evidence is never silently removed.

## PR #27 review discussion and implementation boundary

The review of commit `803a696` reproduced `sqlite3.IntegrityError` when deleting
a project after recording an experiment. New restrictive foreign keys had been
added without integrating them into the existing project lifecycle. A blanket
cascade would remove research provenance and could leave active workers without
their source packages; a blanket ban on all experiment projects was too restrictive.
The agreed policy is explicit confirmation, active-work guards, reference checks,
and transactional cleanup of eligible records.

Reports live in the Conexus workspace rather than an authoritative relational
index of experiment/result references. Absence of a local reference, or a failed
remote lookup, cannot establish that history is unused. This increment therefore
blocks deletion of projects with backtest evidence with an actionable explanation;
it does not claim to identify actual referencing reports. A future reference index
must enumerate report IDs/titles before selective history deletion can be enabled.
The separately discussed history-deletion operation remains unimplemented and
must refuse deletion when reports reference the history, listing those reports.

Checks and cleanup use `BEGIN IMMEDIATE` in the strategy database. This serializes
experiment creation/progression with deletion. It does not create a distributed
transaction with the separate runtime recipe-draft store or Conexus; the existing
service removes the recipe draft after the repository transaction commits.
Standalone job submission races across request preparation and job insertion are
not covered by this transaction and require a separate lifecycle coordination fix.

Regression coverage includes recorded, active and terminal experiments, explicit
confirmation, queued/running standalone jobs, shared source references,
unreconciled results, retained terminal jobs and injected rollback failures.
These local tests do not establish live-data end-to-end validation or green GitHub
CI. The shared frontend/local-agent dependency failures noted in review are a
separate concern; syncing the shared fix and rerunning full CI remain follow-up work.

## Record an experiment

The integration test `test_experiment_with_real_runtime_engine` runs two
validation trials and one winner-only test trial on synthetic market data.
The current-runtime case exercises the candidate-order tie-break. In the frozen
case, two portfolio weight limits produce different validation returns. The
test changes live inputs and independently reruns the original protocol,
comparing the candidate scores, winner and all three trials' outputs.
A repeated `/run` on the original terminal experiment reuses its existing jobs.

`POST /api/experiments` creates a recorded experiment, immutable source
candidates, and one planned validation trial per candidate in one transaction.
It does not schedule backtests, select a winner, or run the test period.
`GET /api/experiments?project_id=...` lists records; `GET /api/experiments/{id}`
returns the protocol, candidates, and all trials regardless of status.

Example request (replace the project and revisions with existing ones):

```json
{
  "project_id": "research",
  "strategy_id": "main",
  "base_revision": 1,
  "validation_revision": 1,
  "candidates": [
    {"momentum_20d": {"window": 10}},
    {"momentum_20d": {"window": 30}}
  ],
  "validation": {"start": "2024-01-01", "end": "2024-12-31"},
  "test": {"start": "2025-01-01", "end": "2025-12-31"},
  "selection_metric": "sharpe",
  "selection_direction": "maximize",
  "tie_break": "candidate_order",
  "max_trials": 3,
  "max_concurrency": 1,
  "confirm_python_execution": true
}
```

Candidate validation probes execute trusted local Python, so creation requires
the same explicit confirmation as other Python execution endpoints. Creation
requires an existing validation package; open/save the project's validation
workspace first if it has none. Invalid inputs return 422, missing packages
return 404, and missing execution confirmation returns 409.

Optional `training` has the same start/end shape. Dates are inclusive: training
must end before validation starts, and validation must end before test starts.
The trial budget must cover all validation candidates and one reserved test
trial. Test trials are created only after validation selection. The serial
orchestrator enforces this count budget and one outstanding job per experiment.

Project settings (including existing benchmark and cost settings), base source
hash, validation source/version, and environment information are copied into the
protocol. Source-identical candidates reuse immutable packages, while each
experiment keeps independent trial identifiers. Candidates edit function defaults;
explicit arguments in strategy code can override those defaults. Parameter
influence is not automatically certified.

`data_manifest_id` is an optional reference for the snapshot interface in #15.
When supplied, creation verifies the manifest and pins its ID plus the current recipe
draft in the protocol. Every validation and test job uses this ID; missing or corrupt
objects fail the job. Without an ID, the experiment reads current runtime data.
Existing protocols marked `unverified` keep their original current-runtime behavior.
Date validation alone does not establish PIT correctness or prevent arbitrary Python from accessing future data.
Queries retain failed, cancelled, and interrupted rows. There is no model-fitting
stage, rolling-window orchestration, or frontend yet.

## Safely stop an experiment

`POST /api/experiments/{id}/cancel` returns 202 (404 if missing). It is
idempotent, requires no Python execution consent, and preserves terminal states.

- Unstarted trials become `cancelled`; queued jobs become `interrupted` with
  `EXPERIMENT_CANCELLED` and cannot restart. Atomic claim/cancel writes decide
  whether a queued job runs.
- Running trials finish and retain their results. The experiment stays
  `cancelling`, blocks deletion, then becomes `cancelled`. No further trial starts.
- Optional positive integer `max_runtime_seconds` sets a soft budget from first
  start; null/omitted means unlimited. Queue time and downtime count; restarting
  does not reset it. Database UTC wall-clock timing has second precision and is
  affected by clock adjustments.
- Expiry uses the same stop path with `Runtime budget exhausted` and queued-job
  code `EXPERIMENT_TIME_BUDGET_EXHAUSTED`. Expired queued jobs cannot be claimed.
  The first stop reason wins. Committed experiment completion is preserved;
  otherwise expiry precedes reconciliation, without discarding stored results.

A live worker retains its job lock and can finish after a stop. If the worker
exits, the recovering job manager acquires that lock and reconciles the stopped
trial. It adopts the result already saved under the job ID, or records
`EXPERIMENT_WORKER_INTERRUPTED` when no result was committed. Recovery also
settles expired queued trials when the job manager starts. A failed status poll
is retried while the experiment driver is active. These controls impose a soft
deadline. Existing execution tables migrate transactionally.

## Run a recorded experiment

Call `POST /api/experiments/{id}/run` with
`{"confirm_python_execution": true}`. It returns 202 and starts background
progression through the existing `BacktestJobManager` and canonical engine.
Creation alone still never starts backtests. Experiments with a `training` window
are rejected at start (422): fitting is not implemented and must not be silently
skipped. This increment supports fixed source-parameter candidates.

All validation candidates run serially using their frozen source, validation
revision and project settings. Failed candidates retain their error and do not
prevent other candidates from running. Selection requires reliable execution,
no reported research-invalid reasons, and a finite value of the chosen metric.
The saved direction determines the winner; exact ties use candidate order.
No eligible candidate means a failed experiment without a test trial. Exactly
one winner is then evaluated over the test dates; its score never changes the
validation selection. Test failure does not trigger selection of another winner.

Job insertion and trial linkage commit together. Repeated starts and concurrent
progression reuse the same job IDs, including after reopening the database.
After a process restart, call the same run endpoint to resume orchestration;
completed experiments return their existing state instead of rerunning the test.
The existing backtest manager may independently recover previously queued jobs.
No automatic retry is created for failed trials. The budget counts attempted
jobs, including failures; it does not impose a wall-clock deadline or forcibly
terminate user Python.

Read `execution.status`, `execution.selection` (scores and exclusions), and each
trial's status/job/result/error. The frozen protocol's `execution_status` describes
its creation state only. `succeeded` means the workflow completed, not that the
strategy is profitable or investment-valid. Execution reports `data_mode=snapshot` for a
pinned protocol, and `data_mode=current_runtime` otherwise. The latter can read different partitions
between trials. Both report `out_of_sample_verified=false`: freezing data alone
does not establish PIT correctness or prevent access to held-out observations.


## Replay a frozen experiment

Call `POST /api/experiments/{id}/replay` with an empty body after a snapshot-backed
experiment has succeeded, failed or been cancelled. The 201 response contains a
new experiment ID and a `replay_of` link to the source. The new record reuses the
source protocol, candidate packages, validation revision, snapshot and settings.
It starts with fresh planned validation trials. Call `POST /api/experiments/{new_id}/run`
with `{"confirm_python_execution": true}` to execute them. The original record keeps
its own trials and results. Each successful replay request creates a separate record.

The `protocol.candidate_source_sha256` map identifies each candidate's saved
source. For older pinned protocols, replay derives these checksums from the saved
base source and parameter edits and validates them against the retained revisions.
The new record stores the checksums. Legacy records marked `unverified` cannot
be replayed. If a replay itself is replayed, `replay_of` identifies its immediate
parent.

An unknown source ID returns 404. A source that is still running, has never run,
or lacks the required frozen inputs returns 409. The endpoint rejects input
overrides with 422. A replay repeats candidate selection on validation data and
then evaluates the selected candidate on the original held-out dates. Reusing
those dates checks historical reproducibility. An independent out-of-sample
conclusion requires an untouched period. Execution retains `out_of_sample_verified=false`.
