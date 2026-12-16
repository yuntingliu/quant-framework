# Portfolio constraints architecture

How sector, benchmark-deviation and risk-budget constraints move through
AlphaLab: which module owns each step, what one backtest does with them, what a
Run records, and where the current limits are. The rules themselves (objects,
point-in-time inputs, calculation semantics, tolerances, failure codes) are
normative in [Strategy SDK contract §14](02_STRATEGY_SDK_V1_CONTRACT.md#14-portfolio-contract);
this document links there rather than restating them. For writing a strategy
that uses constraints, see the [SDK guide](06_ALPHALAB_SDK_GUIDE.md).

The feature was delivered for issue #19.

## The one-paragraph version

A **rule set** (`PortfolioConstraintSet`) declares group-weight, benchmark
deviation and risk-budget limits. Rules come from two **layers**: the project's
settings, which strategy code cannot change, and the strategy's own
`PortfolioDecision`. A strategy reads dated **constraint data**
(`PortfolioConstraintData`: industry classifications and benchmark weights
known on the decision date) and may pass rules and data to `optimize_portfolio`,
which either returns weights that pass every rule or raises a structured
`PortfolioOptimizationError` with adjustment options it never applies itself.
The core then checks the **target** weights against both layers with data it
builds itself, sizes the orders, and checks the **planned** post-trade
portfolio again; a plan that would worsen a violation is not booked. Every check
records the data version and rule fingerprints, so it can be re-run
independently.

## Module boundary

```text
RQ data recipe        CONSTRAINT_CLASSIFICATIONS, INDEX_WEIGHTS
    |                 -> rq.daily_factors (industry codes), rq.index_components (weights)
    v
runtime store
    |
    v
engine._prepare_data  loads what the strategy declares plus what project rules need
    |
    +--> strategy worker (child process)
    |        ConstraintInputs --> PortfolioContext.constraint_data()
    |        strategy code --> optimize_portfolio(constraints, constraint_data)
    |        PortfolioDecision --> target check (both layers)
    |
    +--> event engine (main process)
             ConstraintInputs (same frames) --> order sizing --> planned check
             book the plan, or block it through the ordinary rejection path
             run diagnostics: evidence, summary, data-version cross-check
                 |
                 v
apps/api              summary, events?kind=constraints, job failure details
    |
    v
desktop               validation workbench tab, strategy preview panel
```

The dependency direction is one-way: `alphalab/sdk/v1` defines the objects and
the arithmetic and imports nothing from `alphalab/strategy`; the core imports
the SDK. Both the optimizer's final check and the core's two checks call the
same `evaluate_constraints`.

### Who owns what

| Concern | Owner | Entry point |
| --- | --- | --- |
| Rule objects, validation, fingerprints | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `PortfolioConstraintSet`, `GroupWeightConstraint`, `BenchmarkDeviationConstraint`, `RiskBudgetConstraint`, `RiskModelSpec` |
| Dated constraint data, `data_version` | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `PortfolioConstraintData`, `constraint_data_from_frames` |
| Risk-model window and covariance | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `estimate_risk_model`, `returns_from_bars` |
| Group weights, deviations, risk contributions, checks | SDK | [`sdk/v1/constraint_math.py`](../alphalab/sdk/v1/constraint_math.py): `evaluate_constraints` |
| Bounded check records | SDK | [`sdk/v1/constraints.py`](../alphalab/sdk/v1/constraints.py): `ConstraintCheck`, `constraint_check_record`, `binding_checks` |
| Constrained optimization and infeasibility diagnosis | SDK | [`sdk/v1/research.py`](../alphalab/sdk/v1/research.py): `optimize_portfolio`, `PortfolioOptimizationError` |
| Strategy access to the data | SDK | [`sdk/v1/model.py`](../alphalab/sdk/v1/model.py): `PortfolioContext.constraint_data`, `PortfolioDecision` |
| Project rules, data requirements, core inputs | core | [`strategy/portfolio_constraints.py`](../alphalab/strategy/portfolio_constraints.py): `project_constraint_set`, `constraint_requirements`, `ConstraintInputs` |
| Target check in the worker | core | [`strategy/sdk_runtime.py`](../alphalab/strategy/sdk_runtime.py): `_validate_decision` |
| Planned check, blocking, run summary | core | [`strategy/engine.py`](../alphalab/strategy/engine.py): `_execute_target`, `_portfolio_constraint_record` |
| Syncing classifications and index weights | data | [`dataio/recipes.py`](../alphalab/dataio/recipes.py), [`dataio/rq_frames.py`](../alphalab/dataio/rq_frames.py): `normalize_rq_instrument_industry`, `normalize_rq_index_components` |
| Datasets locked for a backtest | API | [`services/strategy_service.py`](../apps/api/services/strategy_service.py): `_runtime_datasets_for_backtest` |
| Failure details of a backtest job | API | [`services/backtest_job_service.py`](../apps/api/services/backtest_job_service.py): `_error_details` |
| Summary and constraint event pages | API | [`services/result_service.py`](../apps/api/services/result_service.py): `build_backtest_summary`, `get_backtest_event_page` |
| Display | desktop | [`components/shared/PortfolioConstraints.tsx`](../apps/desktop/src/components/shared/PortfolioConstraints.tsx), [`lib/portfolioConstraints.ts`](../apps/desktop/src/lib/portfolioConstraints.ts) |

The division to keep in mind: **the SDK decides what a rule means; the core
decides what is booked.** A strategy may compute, optimize and declare as it
likes, but only the core's checks, on data the core built, decide whether a
target is accepted and whether a plan reaches the ledger.

## Concepts

### Rule set and layers

A `PortfolioConstraintSet` holds constraints, a `schema_version` and a
`tolerance`; `constraint_set_sha256` fingerprints its canonical JSON. A rule set
carries no date, so one project rule set applies across a whole backtest.

| Layer | Where it lives | Who can change it |
| --- | --- | --- |
| `project` | `project.settings["portfolio_constraints"]`, frozen with the Run settings | the project owner, not strategy code |
| `strategy` | `PortfolioDecision.constraints` | the strategy, per decision |

All rules are hard limits. Both layers are checked independently; a strategy
can only tighten what the project allows. Contract §14.2 and §14.6 define the
precedence.

### Constraint data and `data_version`

`PortfolioConstraintData` holds, for one `as_of` date, each classification's
latest snapshot on or before that date and each benchmark's latest weighted
snapshot (the latest date on which any member has a weight; every member of
that date must have one). `data_version` is the SHA-256 of that content, including `as_of`. A
decision that names a `constraint_data_version` must match the core's own data
for its date.

Classifications are numeric provider codes stored as `rq.daily_factors` fields
named `<source>:<level>`, for example `citics_2019:1` (code `"62"` is computers).
The framework ships no code-to-name table; strategies define readable names as
their own constants. Benchmark weights are `rq.index_weights`, which RQData
publishes monthly, so a `max_staleness_days` of at least 35 is advisable.
Classifications have no age limit unless a rule sets
`classification_max_staleness_days`; the age is measured per security, from
the date of the code it actually uses, so a partial sync cannot hide an old
group behind a newer snapshot date. A sync fails when the provider returns no
classification rows for a snapshot date.
The research recipe classifies every index member as of each snapshot date, so
a backfill keeps the classification of a member that has since left the index.

### Risk model

A `RiskBudgetConstraint` names a `RiskModelSpec` (`lookback`,
`minimum_observations`, estimator). The window is selected by date and ends on
the decision date; complete sessions are then counted inside it, and an
incomplete session is never replaced by an older one. The optimizer and the core
call the same `estimate_risk_model` on the same unfiltered returns, so they see
the same covariance. Returns have one row per session date; timestamps are
reduced to dates before duplicates are checked.

A book with no risky holdings needs no covariance. Its risk-budget checks are
`not_evaluated` with `NO_RISKY_HOLDINGS` and neither fail a target nor block a
plan: an all-cash target, a full exit, and an unfilled first plan all pass.

### Check and check record

A `ConstraintCheck` is one rule on one subject (a group or a security): layer,
id, kind, stage, actual value, bounds, tolerance, slack, status (`pass`, `fail`,
`improved`, `not_evaluated`) and both fingerprints. `constraint_check_record`
fits a list of checks into a byte budget: it keeps every check that did not
pass, keeps the five tightest passing checks per rule and stage, counts the
passing checks it omitted, and raises rather than drop evidence of a failure.
`binding_checks` lists passing checks within `BINDING_SLACK` of a bound.

## One backtest, end to end

1. **Load.** `run_strategy_backtest` merges the strategy's `DATA_REQUIREMENTS`
   with `constraint_requirements` of the project rules, so project rules load
   their classifications and benchmarks even when the strategy declares none.
   The API locks the same datasets. For benchmark members outside the
   universe, the classification fields are loaded too, so industry-level
   benchmark weights count every member.
2. **Decide.** In the worker, `PortfolioContext.constraint_data()` returns the
   data for the decision date from `ConstraintInputs`, with `returns_through`
   set by the engine: the previous day for a decision at the open (and for
   handlers after an open execution), the decision date at the close. The
   optimizer and both core checks end their risk windows on it, so an opening
   decision never depends on that day's close. The strategy may call
   `optimize_portfolio(..., constraints=..., constraint_data=...)`. The
   optimizer adds the rules to SLSQP (minimum variance, risk parity, max
   Sharpe) or projects its unconstrained target onto them (equal weight, HRP),
   then re-checks the result with `evaluate_constraints` and refuses to return
   weights that fail.
3. **Target check.** `_validate_decision` checks the decision's weights against
   both layers using the worker's `ConstraintInputs`. A failure stops the run
   with an `SdkRuntimeError` whose `details` carry the full check record.
4. **Size orders.** The engine applies trading state, capacity, cash and costs
   as for any decision.
5. **Planned check.** `_execute_target` checks the executable holdings,
   measured against the pre-trade NAV that sized the orders, with the engine's
   own `ConstraintInputs`; risk windows end on the previous session for an
   open execution, because today's close is not yet known. Both books are
   evaluated over the groups of every security held before or after the
   trades, so a sector that only one side holds is compared at zero weight.
   A plan passes if
   every check passes or every violated
   check moves strictly closer to its bound (`improved`). Otherwise the plan is
   not booked: holdings, cash and cost basis stay as they were, the symbols are
   recorded under the `portfolio_constraint` rejection reason, turnover and costs
   are zero, and the strategy receives a `rejection` event, not a `fill`. The
   backtest continues. The blocked plan keeps the same evidence as a booked
   one, so its data version is verified too.
6. **Handlers.** `fill` and `rejection` handlers run after the execution and
   are recorded like session events; a target one of them returns goes
   through the target check and keeps its evidence.
7. **Record.** `_portfolio_constraint_record` summarizes the evidence, rebuilds
   the data for every distinct `data_version`, and reports any version that
   differs.

## Failures and where they surface

| Failure | Raised by | Code | Effect |
| --- | --- | --- | --- |
| Invalid rule | rule objects | `CONSTRAINT_SPEC_INVALID` | project rules: preview or backtest fails before loading data; strategy rules: fails at the decision |
| Missing, future, stale, duplicate or invalid data | constraint data | `CONSTRAINT_DATA_*`, `UNCLASSIFIED_SECURITY` | fails; never treated as an optimization problem |
| Bad optimizer input or too little history | optimizer | `INVALID_INPUT`, `INSUFFICIENT_HISTORY` | strategy raises; run fails with details |
| Unusable covariance | optimizer | `COVARIANCE_INVALID` | as above |
| Rules cannot hold together | optimizer | `CONSTRAINTS_INFEASIBLE` | as above, with conflicting rules and adjustment options |
| Solver did not converge | optimizer | `SOLVER_FAILED` | as above, with solver status |
| Solver result fails its own check | optimizer | `SOLUTION_VIOLATES` | as above; the weights are discarded |
| Target weights violate a rule | core, worker | `PORTFOLIO_CONSTRAINT_VIOLATION` | run fails with the failing checks |
| Plan would worsen a violation | core, engine | warning `PORTFOLIO_CONSTRAINT_BLOCKS` | plan not booked; run continues |
| Rebuilt data differs from the recorded version | core, engine | warning `PORTFOLIO_CONSTRAINT_DATA_MISMATCH` | reported in the summary |

Adjustment options come from a linear program that measures, in each rule's own
units, how far the linear limits (single-name cap, group bounds, benchmark
deviations, turnover) would have to move. Option 1 is the smallest total
relaxation; for each limit option 1 moves, a further option is the smallest
relaxation that leaves that limit untouched, up to four options in all. They are
advice only.
Risk budgets are nonlinear and are not part of this diagnosis. With one
active, each suggestion has `sufficient: false` and the message says the
options resolve the linear conflict only; a solver failure with a risk budget
names it as the suspect. One risk-budget conflict is exact and found before
solving: when a budget's subjects cover every candidate and
`subjects x upper < 1`, it cannot hold, because contributions sum to 1, and
the optimizer suggests raising the upper to at least `1/n`. Another is the
gross capacity: when `n x max_weight < target_gross`, the two options (raise
the cap, lower the gross) both force equal weights, so each is marked
sufficient only if that equal-weight portfolio passes the turnover limit and
the active rules.

## What a Run records

| Record | Location | Contents |
| --- | --- | --- |
| Target evidence | each decision event, `portfolio_constraints` | stage, `as_of`, `data_version`, `returns_through`, both fingerprints, bounded checks, binding limits, unclassified symbols, risk-model windows |
| Planned evidence | each execution row, `portfolio_constraints`, `plan_blocked` | the same for the planned check |
| Counter | execution rows and summary | `portfolio_constraint_rejection_count` |
| Run summary | `run_diagnostics.portfolio_constraints` | rule fingerprints, check counts by status, plans passed/improved/blocked, blocked dates, binding limits, unclassified symbols, covariance repairs, `data_versions`, `data_version_mismatches` |
| Failure | backtest job `error_code`, `error_details`; preview HTTP 422 `detail.details` | the structured violation or optimizer error |

A Run records data versions, not copies of the data. To re-check a Run, rebuild
the data for a check's `as_of` from the same runtime store with
`constraint_data_from_frames`, confirm the `data_version`, and call
`evaluate_constraints`. If the store has since been updated, the version differs
and the mismatch is visible; restoring the original data is the job of the
research snapshots in issue #15.

The API exposes the summary at `GET /api/backtests/{id}/summary` and the
evidence, one page at a time, at `GET /api/backtests/{id}/events?kind=constraints`,
in the order it happened across both stages; `order=desc` pages newest first.
Fingerprints are public audit identifiers and are not redacted.

## Trust boundary

**The planned check is the hard guarantee.** The target check runs in the
strategy's child process, beside the strategy code; it gives early, readable
failures but cannot stop code that deliberately tampers with its own process.
The planned check runs in the engine's process on data the engine built, and
nothing reaches the ledger without passing it.

**Strategy-supplied data is never trusted.** A decision may name a
`constraint_data_version`, but the core checks against its own data and rejects
a mismatch. Optimizer diagnostics a strategy attaches to a decision are never
used for a check.

**Suggestions are never applied.** Neither the optimizer nor the core relaxes a
rule, drops a rule, or switches optimization method. Changing a limit is the
user's decision.

## Current constraints

- **Project rules have no editor and are validated late.** They are set through
  project settings (the project API or the Agent), stored as given, and parsed
  when a preview or backtest starts.
- **Risk budgets are slow on large universes.** Each is a nonlinear SLSQP
  constraint; 300 securities with one risk cap each take about a minute per
  optimization.
- **Solver behaviour depends on the scipy version.** Max Sharpe with a tight
  group risk cap can return `SOLVER_FAILED` on scipy 1.15 and converge on 1.18.
  The error is structured; no weights are returned.
- **Bounds are limited to what the contract defines.** Benchmark deviation is
  symmetric, risk budgets have upper bounds only, and there are no soft
  constraints or user-defined groups; see contract §14.8.
- **No classification fallback.** The optional `CURRENT_CLASSIFICATION_SNAPSHOT`
  mode of contract §14.4 is not implemented; missing dated classifications fail
  or use the declared `missing_policy`.
- **Data is versioned, not frozen.** Reproducing a Run after a store update
  needs issue #15.
- **Strategy history at the open includes the same session.** The SDK context
  filters bars by `date <= as_of`, so `context.history(...)` in a
  `session_open` handler returns that day's close. This predates #19 and
  affects every open-time strategy. Constraint risk windows are not affected:
  the optimizer and the core both stop at `returns_through`.
- **No risk-service view.** The risk service is not part of this codebase yet;
  it can read the JSON API above.

## Adding a constraint kind

1. Define a frozen dataclass in `constraints.py` with a `kind`, register it in
   the constraint type map so `PortfolioConstraintSet.from_dict` accepts it,
   and extend `classifications` or `benchmarks` if it needs data.
2. Implement its value and checks in `evaluate_constraints`
   (`constraint_math.py`). This is the definition every stage uses.
3. Add its solver inequalities in `research.py`, and, if it is linear, an
   elastic row in the infeasibility diagnosis.
4. If it needs a new kind of data, extend `constraint_data_from_frames`,
   `constraint_requirements`, and the data recipe.
5. Update contract §14 and add cases to `tests/strategy/test_sdk_research.py`
   (every optimizer method) and `tests/strategy/test_portfolio_constraint_math.py`.

The core checks, the records, the API and the desktop need no change: they
handle checks generically.

## Tests

| Area | Tests |
| --- | --- |
| Objects, data, arithmetic | `tests/strategy/test_portfolio_constraint_data.py`, `test_portfolio_constraint_inputs.py`, `test_portfolio_constraint_math.py`, `test_portfolio_constraint_check_record.py` |
| Optimizer | `tests/strategy/test_sdk_research.py`, and `test_optimizer_upstream_parity.py` for unchanged results without constraints |
| Core checks and blocking | `tests/strategy/test_portfolio_constraint_verification.py`, `test_portfolio_decision_constraints.py` |
| Whole backtests | `tests/strategy/test_portfolio_constraint_backtest.py` |
| Review edge cases (PR #61) | `tests/strategy/test_portfolio_constraint_edge_cases.py`, `tests/dataio/test_constraint_data_sync.py` |
| API | `tests/api/test_portfolio_constraint_results.py` |
| Desktop | `apps/desktop/tests/portfolioConstraints.test.ts` |

## Where to go next

- [Strategy SDK contract §14](02_STRATEGY_SDK_V1_CONTRACT.md#14-portfolio-contract)
  — the normative rules.
- [SDK guide](06_ALPHALAB_SDK_GUIDE.md) — using constraints and the optimizer in
  a strategy, and syncing the data.
- [Architecture](01_ARCHITECTURE.md) — where the strategy worker and event
  engine sit in AlphaLab.
