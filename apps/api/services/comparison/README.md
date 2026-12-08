# Comparison runner (Issue #8)

Compares agent configurations A/B/C on the same tasks and records one `TrialRecord` per trial:
initial state, isolation/reset, execution status, events, limits, budget and result summary.

Everything in this folder is a thin harness. It does not add a financial calculation or backtesting
engine; configuration B calls the same AlphaLab endpoints that the Conexus tools already use.

## Running it

There is no CLI. Drive it from Python, from the repository root, with the project venv:

```powershell
.venv\Scripts\python.exe -c "from apps.api.services.comparison import ComparisonRunner, Config; r = ComparisonRunner().run([Config.A, Config.B, Config.C]); print(len(r))"
```

```python
from apps.api.services.comparison import ComparisonRunner, Config, Limits, create_adapter

runner = ComparisonRunner()          # default TaskLoader = the built-in stub tasks
records = runner.run(
    [Config.A, Config.B],            # configurations to compare
    task_subset=["stub_strategy_backtesting"],
    repetitions=3,
    seed=42,                         # reproducible interleaved order
    use_doubles=True,                # default: test doubles only
    limits=Limits(time_s=120, steps=40),
    adapters={config: create_adapter(config) for config in (Config.A, Config.B)},
    artifact_dir="scratch/comparison-runs",
)
for rec in records:
    print(rec.trial_id, rec.config.value, rec.task_id, rec.execution["status"], rec.is_complete)
```

`record.to_dict()` returns the serializable trial record. Omitting `adapters` keeps the runner
bookkeeping-only (no adapter is executed). Every record carries `execution_mode`:
`"bookkeeping_only"`, `"scripted"` (adapter + `use_doubles=True`), or `"live"`
(adapter + `use_doubles=False`; no real live execution is wired, see Known limits).

## Task subsets

The only task source today is `TaskLoader`'s built-in stubs: one placeholder task per category
(`data_diagnosis_repair`, `factor_implementation`, `strategy_backtesting`,
`risk_execution_explanation`, `result_auditing`, `failure_recovery`), with ids of the form
`stub_<category>`.

- `task_subset=None` or an empty list runs every task.
- `task_subset=[...]` runs only the matching `task_id`s; unknown ids are silently skipped, so a
  typo yields fewer trials, not an error.
- Pass your own tasks with `ComparisonRunner(TaskLoader([Task(...), ...]))`.

The real task manifest format is still open (Issue #7), which is why only stubs exist.

## Repetitions and ordering

`repetitions=N` multiplies every (config, task) pair by N. Trial counts are
`N * len(configs) * len(tasks selected)`, e.g. 2 configs x 6 stub tasks x 2 repetitions = 24.

With `interleave=True` (the default) the plan is shuffled so configurations are mixed in time, and
the seed is recorded in every record as `reproducibility.interleave_seed`. Pass `seed=` to pin it;
when omitted a random seed is generated and recorded, so any run can be replayed:

```python
records = runner.run([Config.A, Config.B], repetitions=2, seed=7)
replay = ComparisonRunner().run([Config.A, Config.B], repetitions=2, seed=7)  # same order
```

`reproducibility` also holds `repetition_index`, `repetition_count`, `plan_size` and the trial's
`interleaved_order` (its position in the shuffled plan), so the full order can be reconstructed from
the records. With `interleave=False` the declared order is kept and `interleave_seed` is `None`.

## Limits, timeouts and cancellation

Limits are enforced per trial by the runner, which consumes the adapter's event stream from a worker
thread and checks the deadline, the cancel flag and the counters between events:

| Field | Enforced from | Resulting status |
|---|---|---|
| `time_s` | wall clock | `timeout` (`errors[0].code == "TIMEOUT"`) |
| `steps` | number of events | `failed`, `LIMIT_EXCEEDED` |
| `tokens` | `event["usage"]["total_tokens"]` | `failed`, `LIMIT_EXCEEDED` |
| `cost_usd` | `event["cost_usd"]` | `failed`, `LIMIT_EXCEEDED` |

**Which phases `time_s` covers.** `time_s` is a per-trial wall-clock limit covering `setup` **and**
`run` (event streaming): the deadline is `trial_start + time_s`, setup time counts against it, and
run is stopped when the deadline passes. `adapter.stop()` has its **own** bound, not counted in
`time_s`. Two extra knobs bound individual phases; a phase blocked past its bound cannot prevent
writing a closed terminal record, and the timed-out phase is recorded:

| Field | Bounds | On timeout |
|---|---|---|
| `setup_timeout_s` | `adapter.setup()` alone; default min(remaining `time_s`, 30s) | `timeout`, `phase="setup"` |
| `stop_timeout_s` | `adapter.stop()` alone; default `time_s`, else 1s | `timeout`, `phase="stop"` |

`setup()` runs in a bounded daemon thread; `stop()` is called once, bounded; a blocked `setup` or
`stop` still yields `is_complete=True`, `timestamps.end`, `timestamps.duration_s` and a `TIMEOUT`
entry whose `phase` is `setup`, `run`, or `stop`. A blocked worker thread is left as a daemon; the
record is still closed.

**Cancellation is checked before dispatch:** a pre-cancelled trial (cancel event already set, or
`runner.cancel()` called beforehand) does **not** call `adapter.setup()` or `adapter.run()`; it is
recorded `cancelled` with a closed terminal record. A trial in flight when cancellation is set is
recorded `cancelled` and the remaining plan is skipped.

Every outcome still produces a closed record: `is_complete=True`, `timestamps.end` and
`timestamps.duration_s` set, and an entry in `results.errors`.

Cancel a run from another thread either with an event or with the runner itself; the trial in flight
is recorded as `cancelled` and the remaining plan is skipped:

```python
runner = ComparisonRunner()
threading.Timer(30, runner.cancel).start()
records = runner.run([Config.A], adapters={Config.A: create_adapter(Config.A)}, limits=Limits(time_s=120))
```

## Persistence

Each finished trial is written to JSON with `redact_obj` applied automatically:

- with `artifact_dir=...`, to `<artifact_dir>/<trial_id>.json`;
- otherwise to `<trial runtime dir>/trials/<trial_id>.json` (removed by `cleanup=True`, the default).

The in-memory record keeps the real artifact path in `results.artifacts`; in the file that path is
redacted to `<abs-path>`, like every other absolute local path and any token/secret-looking value.
**Preserved:** validated route templates (`/api/...`, incl. `{arg}` segments) are never turned into
`<abs-path>`, and fingerprint fields (`sha256`, `sha1`, `sha512`, `sha384`, `md5`, `*commit*`,
`fingerprint`, `digest`, `hash`, e.g. fixture SHA-256 hashes and git commit ids) keep their value;
credential-looking keys are always `<redacted>`. Set `cleanup=False` to inspect the default location,
and call `runner.reset_mgr.cleanup()` afterwards.

### Reset verification

Reset always creates a fresh per-trial isolated environment (temp dirs, fresh provider file).
`reset.performed=true` always. **`reset.verified=true` only after confirming the adapter actually
used the intended state**: the runner hands the adapter the complete trial environment
(`initial_state["env"]`/`["isolated_env"]`, all isolated paths incl. `ALPHALAB_CACHE_DIR`, plus
`cache_dir`, `ALPHALAB_RUNTIME_DIR`, `CONEXUS_LOCAL_ROOT`, `ALPHALAB_MODEL_PROVIDERS_FILE`,
`project_id`; nothing is read from the parent environment) and, after `setup`, reads back what the
adapter saw. Confirmation = adapter echoes the cache path it saw (`observed_cache_dir`, or
`observed_env["ALPHALAB_CACHE_DIR"]`, or `get_observed_cache_dir()`/`get_observed_env()`) matching
the intended isolated cache path. Otherwise `reset.verified=false`, `reset.observed_cache_dir`,
`reset.intended_cache_dir`, `reset.checked` (what was checked) and `reset.reason`.
**Bookkeeping-only trials (no adapter) are never `verified`.** The built-in scripted adapters echo
the intended cache and report `verified=true`, but that is verification of plumbing, not of real
agent behaviour (see Known limits).

## Enabling real runs (opt-in plus a stated budget)

Default is `use_doubles=True`. Nothing calls a model, a search API or a paid service in that mode.

A run is treated as "real" only via `use_doubles=False`, and it is then refused unless both of these
are supplied:

```python
runner.run(
    [Config.A],
    use_doubles=False,
    budget_opt_in=True,          # explicit human opt-in
    total_budget_usd=5.0,        # stated budget, required
)
```

`BudgetGuard.check_real_run()` raises `Real runs require explicit opt-in` when `budget_opt_in` is
false and `Real runs require a stated budget` when `total_budget_usd` is `None`. The failure is
recorded instead of raised: the trial ends `failed` with `results.errors[0].code == "BUDGET_OR_OPTIN"`.
Adapters that report spend through `BudgetGuard.add_cost()` fail with `BUDGET_EXCEEDED` once the
total is passed, and per-event `cost_usd` values are summed into `rec.budget.spent_usd`.

Opting in does not by itself make a live run happen: the adapters in this folder still emit scripted
events (see Known limits). Real execution wiring is the remaining work. (In particular, a run with
no `adapters=` is bookkeeping-only and `reset.verified=false`.)

### Budget accounting and scheduling (finding 1)

- **One shared budget per experiment.** A single `BudgetGuard` is created per `run()` call;
  `total_budget_usd` applies to the experiment total, not per trial.
- **Two cost paths reconciled without double-counting.** Per trial the runner takes
  `max(adapter_reported, event_reported)`: adapters may charge through `BudgetGuard.add_cost()`
  and/or emit `event["cost_usd"]`; reporting the same dollars through both does not double-count;
  any event-only remainder is charged to the shared ledger. Per trial `budget.spent_usd` (trial
  cost), `budget.total_spent_usd` (experiment total after this trial), `budget.within_budget`, and
  `budget.cost_sources` are recorded.
  **Assumption behind `max(adapter_reported, event_reported)`:** both paths are assumed to report
  the *same* spending for a trial (two views of one cost, not two separate charges), so the larger
  one is used and nothing is double-counted. If a future adapter reports *additive* costs (e.g.
  `add_cost` for one portion AND `event["cost_usd"]` for a *different* portion, or several event
  fields for disjoint charges), this rule **must change** — e.g. sum the paths instead of taking
  `max`, or define a single authoritative source — otherwise spend will be under-counted.
- **Over-budget is not silent.** `total_budget_usd` is enforced inside trials AND at trial end:
  a trial whose total reported cost exceeds the budget ends `failed` + `BUDGET_EXCEEDED`, not
  `completed` with `within_budget=false`. A charge that would exceed the budget raises
  `BudgetExceeded`.
- **Scheduling rule.** Before scheduling each trial, the runner stops if
  `remaining = total_budget_usd - spent_usd` is `<= 0` **or `< reserve`**. `reserve` is
  `per_trial_reserve_usd` if given, else **the largest single-trial cost observed so far**
  (`BudgetGuard.max_trial_cost_usd`, starting at 0.0 so the first trial is always schedulable when
  no cost is known). **Unscheduled trials are not run** and `per_trial_reserve_usd=0.0` disables
  the reserve check (still stops once `remaining <= 0`), **but every unscheduled trial is recorded
  in the experiment output** with status `not_run_budget` (config, `repetition_index`, seeded
  `interleaved_order`, `plan_size`, `interleave_seed`, `remaining_usd`, `total_spent_usd`,
  `total_budget_usd`, a `NOT_RUN_BUDGET` error; `reset.performed=false`; `spent_usd=0.0`), so
  results show which configurations got fewer trials.

Adapters that report spend through `BudgetGuard.add_cost()` fail with `BUDGET_EXCEEDED`, and
per-event `cost_usd` values are summed; both feed the same shared ledger.

## How A/B/C differ

| | A | B | C |
|---|---|---|---|
| Agent | OpenCode | OpenCode | Conexus single agent |
| Financial tools | none (SDK/project docs only) | yes, loads `Project-Files.tool.json` and `Project-Run.tool.json` from `integrations/conexus/alphalab-research-agent/tools/` | yes (existing Conexus agent) |
| `create_adapter(...)` | `OpenCodeAdapter(Config.A)` | `OpenCodeAdapter(Config.B)` | `ConexusAdapter()` |
| `adapter_type` in record | `opencode` | `opencode` | `conexus` |
| `get_capabilities()` | `has_financial_tools=False` | `has_financial_tools=True`, `loads_tool_jsons=True` | `has_financial_tools=True` |
| Financial entry points | `[]` | parsed from the tool JSONs | parsed from the same tool JSONs |

The entry-point list is produced by `extract_tool_endpoints()`, which scans the `call()`/`request()`
invocations in the tools' `code` and resolves string concatenations, path-prefix variables and
`?`/`:` alternatives into templates such as `/api/backtests/jobs/{arg}/wait`. **Finite-action
dispatch is pinned:** where a `command` ranges over a finite string list
(`[...].includes(command)`) and a route segment is `name.slice(...)`, concrete routes are emitted
instead of `{arg}` (e.g. `GET /api/backtests/{arg}/validation`, `.../analysis`, `.../attribution`,
`.../robustness`, `.../signals`). It currently yields 45 `(method, endpoint)` pairs. B and C are both derived from those files; if a tool changes an endpoint
the contract test fails until `EXPECTED_ENDPOINTS` in `tests/comparison/test_contract_b_loads_tools.py`
is updated. B and C raise `FileNotFoundError` if a tool file is missing rather than quietly using a
stale list. `Config.D` exists as a placeholder and `create_adapter(Config.D)` raises `ValueError`.

**What is NOT matched across A/B/C**

- **Model and provider:** not pinned or recorded; each side inherits its own default.
- **Prompt / system instructions:** A and B share the OpenCode adapter but the prompt is not
  normalised; C uses whatever the Conexus agent uses.
- **Tool surface:** deliberately different (A has no financial tools). B and C now share the same
  entry-point list, but how they reach it (MCP wrapper vs Conexus agent) is not normalised.
- **Harness behaviour:** the OpenCode and Conexus adapters are separate implementations with their
  own setup/stop paths, event vocabularies and retry behaviour. Nothing normalises event shape
  beyond the shared `TrialRecord` envelope.
- **Cache state and warm starts:** every trial is recorded as cold start with an empty cache; the
  isolated per-trial cache path is handed to adapters and `reset.verified` reflects the adapter's
  echoed confirmation (finding 3), but no measurement of real cache contents is taken.
- **Limits:** the runner enforces the same limits for every configuration, but adapters only respect
  them through the stop/stream mechanism; an adapter that ignores `stop()` still leaves work running.
- **Task difficulty and fixtures:** stub tasks carry no starting files or fixtures, so all three
  configurations face the same empty starting state.
- **Scoring:** there is no scoring or pass/fail evaluator; `pass_conditions` are stored but never
  checked. Comparisons are by inspection of the records.

## Known limits

- **Tested only against test doubles.** The OpenCode adapter and the A/B/C runs have only been
  tested against test doubles (scripted events, fake/hanging adapters and stub tasks), never against
  a live `opencode` process and never against a real Conexus host. No real model, search API or paid
  service was called.
- The adapters are scaffolds: `run()` yields synthetic events (`opencode.start`, `opencode.done`,
  `conexus.start`, `conexus.done`, ...) and does not spawn a process, stream a real event log or
  parse a real OpenCode event log.
- No token or cost accounting is captured from a real run; `resources.tokens` and
  `resources.cost_usd` only reflect values present in emitted events.
- Redaction is applied automatically to the persisted JSON, but the in-memory `TrialRecord` keeps
  raw values; call `redact_obj(record.to_dict())` before logging one yourself.
- Reset is a temp runtime dir plus a fresh stub project id (`method` string mentions
  `sdk-v1-default`, but no real project is created). `ALPHALAB_RUNTIME_DIR`, `ALPHALAB_CACHE_DIR`,
  `CONEXUS_LOCAL_ROOT` and `ALPHALAB_MODEL_PROVIDERS_FILE` are the isolated paths; temp dirs are
  removed at the end of a run unless `cleanup=False`. `reset.performed=true` always;
  `reset.verified=true` only with adapter-confirmed intended cache path (see Reset verification);
  bookkeeping-only trials are not verified.
- Records are persisted one file per trial; there is no aggregate run index or database.
- Task manifest loading is stubbed pending Issue #7, so subsets only work against the built-in stub
  ids.
- `interleave_seed` is recorded, but the code that builds the plan must stay unchanged for a replay
  to match.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tests/comparison -q
```
