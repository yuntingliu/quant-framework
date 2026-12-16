# AlphaLab Strategy SDK v1 Contract

> Design status: accepted and versioned contract.
>
> Implementation status: implemented. Strategy SDK v1 is the only active
> authoring and execution contract. Legacy pipeline tables are retained only
> for one-time migration and frozen historical records.

## 1. Purpose

AlphaLab Strategy SDK v1 makes Python the single source of truth for strategy
logic. Parameter forms, expression builders, factor research, signal modeling,
portfolio policy, execution settings, Codex edits, previews, and backtests are
different views or invocations of the same saved Python source package. The
authoring project contains `strategies/<strategy_id>.py` and shared independent
`factors/*.py` units; each runtime package deterministically assembles exactly
one selected strategy with the shared factor library into one complete module.
`strategy.py` remains a compatibility alias for the migrated `main` strategy.

The SDK must preserve both of these properties:

1. common workflows remain editable through structured controls;
2. any supported strategy hook can be replaced with custom Python.

The SDK is a correctness and integration boundary. In `trusted_local` mode it
is not an operating-system security sandbox.

Normative terms such as **MUST**, **MUST NOT**, **SHOULD**, and **MAY** describe
requirements for the v1 implementation.

## 2. Core Decisions

SDK v1 fixes the following architectural decisions:

- A project owns one or more canonical UTF-8 strategy files under `strategies/`
  plus zero or more shared `factors/<factor_id>.py` units. Each strategy retains
  one universe, signal, portfolio and execution contract; strategies are never
  combined into a single module or a shared portfolio implicitly.
- Python source is the only source of truth for executable strategy logic.
- Forms modify exact Python syntax nodes; they do not maintain a parallel JSON
  strategy implementation.
- Decorators and function signatures expose machine-editable metadata and
  parameters.
- Unrecognized valid Python remains executable and is displayed as `custom` in
  structured views.
- Saving creates an immutable strategy revision.
- Every evaluation and backtest executes the exact deterministically assembled
  saved module and records its SHA-256.
- Factor, cross-sectional, stage, and full backtest evaluation differ only by
  the SDK entrypoint invoked.
- The editable source set contains strategy code only. Data access enforcement,
  event delivery, fills, accounting, persistence, and broker authorization stay
  in the core engine.
- Routine authoring does not use a candidate/promotion lifecycle. Scratch code
  enters a project through a normal source edit and revision save.
- Historical runs remain frozen read-only records. A breaking SDK change uses
  a new major SDK version and an explicit persisted-source migration, not
  runtime aliases or permanent compatibility branches.

## 3. Conceptual Flow

```text
Data Workbench       edits the separate acquisition recipe
Factor Workbench     edits persistent factors/<factor_id>.py units
Strategy Workbench   edits strategy.py (@universe/@signal/@portfolio/events/@execution_data_fill/@execution)
Codex                edits those same source units
                              |
                              v
                 deterministic assembly
                              |
                              v
                    validate + save revision
                              |
                              v
                  frozen StrategySourcePackage
                   /          |              \
          factor test   cross-section       backtest
                              |
                              v
                     Run + Artifact + Report
```

There is no separate expression runtime, generated strategy implementation,
Lab strategy, or backtest-only strategy source. Source units are authoring
boundaries, not independent runtimes.

## 4. Public Facade

User modules MUST import supported objects from one versioned facade:

```python
from alphalab.sdk.v1 import (
    BenchmarkDeviationConstraint,
    ConstraintCheck,
    Daily,
    Event,
    ExecutionContext,
    ExecutionPolicy,
    FactorContext,
    GroupWeightConstraint,
    Monthly,
    Parameter,
    PortfolioConstraintData,
    PortfolioConstraintError,
    PortfolioConstraintSet,
    PortfolioOptimizationError,
    PortfolioOptimizationResult,
    PortfolioContext,
    PortfolioDecision,
    RiskBudgetConstraint,
    RiskModelSpec,
    SignalContext,
    SignalResult,
    State,
    StrategyContext,
    UniverseContext,
    UniverseResult,
    Weekly,
    execution,
    execution_data_fill,
    factor,
    neutralize_factor_scores,
    on_event,
    portfolio,
    optimize_portfolio,
    schedule,
    signal,
    universe,
)
```

The facade SHOULD remain small. Internal repositories, data providers, stores,
engines, database connections, and broker clients MUST NOT be exported through
the SDK.

Every strategy module MUST declare:

```python
SDK_VERSION = 1
```

The runner MUST reject a missing or unsupported SDK version before executing
user code.

A module MAY declare literal capability requirements:

```python
DATA_REQUIREMENTS = {
    "bars": ["open", "high", "low", "close", "volume", "amount"],
    "fundamentals": ["roe", "market_cap"],
    "daily_factors": ["roe", "citics_2019:1"],  # a field "<source>:<level>" is an industry classification
    "index_components": ["000300.SH"],
}

RUNTIME_REQUIREMENTS = {
    "numpy": ">=2,<3",
    "pandas": ">=2.2,<3",
}
```

Requirements are runtime-preparation contracts, not installation commands. The
background runner MUST fail before invoking strategy code when the selected
data profile or runtime cannot satisfy them. It MUST NOT install packages or
switch data profiles implicitly, and submission MUST NOT perform a separate
full-range preflight.

## 5. Canonical Source and Module Contract

`strategy.py` MUST contain `SDK_VERSION`, imports, shared constants/helpers,
and all non-factor registrations. It MUST NOT contain a registered `@factor`
function. Each factor unit MUST contain exactly one complete registered
`@factor` function and no second top-level statement. The factor public ID
determines its canonical path. Imports or helpers needed by factor bodies belong
in `strategy.py` and are available after assembly.

The assembler MUST insert factor functions in a stable stored order before the
first signal, portfolio, event, or execution registration. It MUST then validate
the complete result. No source unit may be imported or executed by itself.

A valid assembled project strategy module MUST contain:

- exactly one `@universe` function;
- zero or more `@factor` functions;
- zero or more `@schedule` functions;
- exactly one `@signal` function;
- exactly one `@portfolio` function;
- zero or one `@on_event` function for each event key;
- zero or one `@execution_data_fill` function;
- exactly one `@execution` function;
- arbitrary private helper functions and classes;
- imports available in the configured runtime.

Registered public IDs MUST be unique. By default the Python function name is
the public ID. A literal decorator `id=` MAY provide a stable ID independent of
the function name.

The following is a valid assembled module outline:

```python
from alphalab.sdk.v1 import *

SDK_VERSION = 1


@universe(id="etf_universe")
def etf_universe(context: UniverseContext) -> UniverseResult:
    ...


@factor(id="momentum_20d")
def momentum_20d(context: FactorContext, *, window: int = 20):
    ...


@signal(id="monthly_top1", schedule=Monthly.last_trading_day(at="close"))
def monthly_top1(context: SignalContext, state: State, *, top_n: int = 1):
    ...


@portfolio(id="target_weights")
def target_weights(context: PortfolioContext, signal: SignalResult, state: State):
    ...


@on_event(Event.SESSION_CLOSE, id="daily_risk")
def daily_risk(context: StrategyContext, state: State):
    ...


@execution_data_fill(id="fill_missing_market_state")
def fill_missing_market_state(context: ExecutionContext, rows: pandas.DataFrame):
    ...


@execution(id="next_open")
def next_open(context: ExecutionContext, decision: PortfolioDecision):
    ...
```

The core runner and backtest engine are not appended as editable source. They
load this module, inspect its registry, and invoke its entrypoints.

## 6. Decorators and Metadata

Decorators serve two purposes:

1. register an entrypoint with the SDK runner;
2. expose literal metadata to workbench forms.

The workbench MUST recognize literal decorator arguments. For example:

```python
@signal(
    id="monthly_top1",
    label="Month-end Top 1",
    schedule=Monthly.last_trading_day(at="close"),
)
```

The Signal Workbench can display `Monthly / Last trading day / Close`.

Valid Python that is not a recognized literal remains supported:

```python
@signal(schedule=my_custom_schedule)
```

The workbench MUST display the schedule as `custom`. It MUST NOT execute the
function to guess its meaning and MUST NOT overwrite it through a preset
control without explicit user confirmation.

Decorators MUST preserve the wrapped function's identity and signature. They
MUST register metadata without silently changing strategy results.

## 7. Parameters

Keyword-only function defaults are the canonical parameter definition:

```python
@factor()
def momentum(context: FactorContext, *, window: int = 20, log_return: bool = False):
    ...
```

SDK v1 structured controls MUST support literal defaults of these types:

- `bool`
- `int`
- finite `float`
- `str`
- `None`
- `Literal[...]`
- SDK schedule value objects

Type annotations SHOULD determine editor type and validation. Optional
`Annotated` metadata MAY provide labels, bounds, step sizes, and descriptions.

```python
from typing import Annotated


def momentum(
    context: FactorContext,
    *,
    window: Annotated[int, Parameter(label="Window", minimum=2, maximum=500)] = 20,
):
    ...
```

A form edit MUST update the exact default-value syntax node. It MUST NOT search
the source for a matching number or string.

Dynamic defaults or unsupported annotations remain valid Python but are shown
as `custom` and edited in source mode.

## 8. Source Editing and Round Trips

The Python source set is canonical. Workbench forms are projections of its
concrete syntax tree; the assembled complete module is the canonical validation
and execution artifact.

The implementation MUST use a concrete-syntax-tree editor such as LibCST or an
equivalent comment-preserving mechanism. Regular expressions and global text
replacement MUST NOT be used for semantic edits.

A structured edit follows this sequence:

```text
load current source units and assemble them
  -> locate registered function/decorator/parameter by stable syntax identity
  -> replace one syntax node
  -> preserve unrelated formatting, comments, and custom code
  -> split the result back into the same source-unit boundaries
  -> parse and validate the complete assembled module again
  -> run cross-file import, registry, and output probes
  -> atomically update all affected units and record one immutable revision
```

Clicking a data field inserts SDK Python at the active cursor, for example:

```python
close = context.history("close", window=window + 1)
roe = context.fundamental("roe")
```

Clicking another factor inserts a registry-resolved dependency:

```python
short = context.factor("momentum_20d", window=20)
long = context.factor("momentum_60d", window=60)
```

Registry calls are preferred over direct calls because they make dependency,
parameter, caching, provenance, and cycle handling explicit.

After a `strategy.py` or factor-unit edit, every workbench MUST reparse the
assembled module:

- recognized metadata and defaults return to normal controls;
- supported but unrecognized code is displayed as `custom`;
- syntax or contract errors are displayed without overwriting the source;
- stale previews and evaluations are invalidated.

## 9. Point-in-Time Context

SDK Context objects are immutable capability views. They MUST NOT expose a raw
provider, mutable DataFrame cache, file path, database handle, ResultStore,
PipelineRepository, engine instance, or broker client.

All data methods MUST enforce the current event time. User code cannot request
or observe data later than `context.as_of`.

Common read-only properties include:

```python
context.event
context.as_of
context.calendar
context.universe
context.portfolio
context.last_decision
context.random
```

Common data methods include:

```python
context.current("close")
context.history("close", window=120)
context.history(["open", "high", "low", "close", "volume"], window=120)
context.fundamental("roe")
context.daily_factor("roe")
context.index_components("000300.SH")
context.factor("momentum_20d", window=20)
context.combine_factors(
    weights={"momentum_20d": 0.6, "low_volatility": -0.4},
    normalization="rank",
)
```

`context.random` MUST be a run-seeded random source. Strategy code SHOULD use it
instead of global randomness. `context.as_of` MUST be used instead of the
machine clock.

Missing or unavailable fields MUST fail explicitly. Demo and runtime profiles
MUST never be silently mixed.

`daily_factor()` returns the latest provider value whose date is no later than
`context.as_of`. `index_components()` chooses the latest membership snapshot no
later than that time and intersects it with the core-owned point-in-time
instrument universe. Historical suspension state is joined to market rows as
`paused`/`is_suspended`; the execution engine rejects fills when
`is_suspended` is true.

An optional project-owned `@execution_data_fill` function receives a bounded
`ExecutionContext` and a `pandas.DataFrame` containing only `date`, `symbol`,
`is_suspended`, `limit_up`, and `limit_down` for actual order candidates. It
returns that same frame after filling missing values. The function cannot add,
remove, reorder, or rename rows; cannot replace known values; and cannot edit
prices, volume, amount, instruments, or accounting inputs. Its Context market
history ends before the execution date, so its visible Python cannot fill from
future bars. Any fields it leaves missing remain non-tradable under strict
execution. Price-limit values are finite positive prices, except that a paired
`limit_up == limit_down == 0` explicitly means the session has no price limit.
A single zero is invalid. Provider-side non-positive values are normalized to
missing before the project hook runs, so only validated project code can emit
the paired marker.

## 10. Universe Contract

The universe entrypoint defines strategy eligibility preferences over the
point-in-time instruments made available by the core:

```python
@universe(id="major_etfs")
def major_etfs(context: UniverseContext) -> UniverseResult:
    candidates = context.instruments(asset_type="ETF")
    candidates = candidates[candidates["symbol"].isin(MAJOR_ETFS)]
    return UniverseResult(symbols=candidates["symbol"])
```

`context.universe` is the complete point-in-time instrument set, not an implicit
asset-type filter. Every new project starts from `sdk-v1-default`, whose universe
intersects that set with `context.instruments()` rows where `asset_type == "CS"`.
An Agent creating a fixed, index, sector, ETF, or otherwise restricted strategy
replaces that registered universe function before the initial save; restricted
pools are still intersected with `context.universe`.

The function MAY filter or rank instruments but MUST NOT introduce a symbol not
present in the point-in-time instrument snapshot.

The core remains responsible for data availability, listing dates, stale data,
and non-bypassable tradability eligibility.

## 11. Factor Contract

The canonical factor signature is:

```python
@factor(id="factor_id")
def factor_name(context: FactorContext, *, parameter=default) -> pandas.Series:
    ...
```

The return value MUST be a one-dimensional numeric `pandas.Series` indexed by
symbol.

Validation rules:

- duplicate symbols are invalid;
- infinite values are invalid;
- `NaN` is allowed to represent missing coverage;
- symbols outside the active universe are rejected or removed by the core and
  reported diagnostically;
- the output is immutable after it crosses the SDK boundary;
- the factor MUST be deterministic for the same Context, parameters, and
  runtime fingerprint.

Factor dependencies MUST use `context.factor(...)` for registry tracking.
Cycles fail before evaluation.

Single-factor evaluation MUST load the complete saved module, resolve the
registered factor ID, and invoke that exact function. It MUST NOT translate the
function into another expression runtime.

`context.combine_factors(...)` is the standard Python form for visual
multi-factor selection. It resolves the same registered factor functions as
`context.factor(...)`, aligns them to the active universe, applies `raw`,
cross-sectional `rank`, or `zscore` normalization, and combines them after
normalizing absolute weights to one. Positive weights prefer larger values;
negative weights prefer smaller values. Optional per-factor overrides use
`parameters={"factor_id": {"parameter": value}}`.

The workbench MAY structurally edit literal `weights` and `normalization` in
this call. A single literal `context.factor(...)` call MAY be converted to this
form while preserving literal call parameters. Conditional blends,
neutralization, regime switching, grouping, and arbitrary formulas remain
ordinary Python and MUST display as `custom`; the workbench MUST NOT interpret
them through a second expression language.

The built-in factor library is a catalog of complete SDK Python templates, not
a second factor runtime. Adding a template MUST create a new factor source unit
and merge its declared data requirements into `strategy.py`. From that point the
copied function is ordinary canonical project source: forms edit its literal
defaults, the source editor may replace any supported logic, and evaluation and
backtest invoke that exact function. Template catalog changes MUST NOT mutate a
factor already copied into a project.

## 12. Signal Contract

The canonical signal signature is:

```python
@signal(id="signal_id", schedule=...)
def signal_name(
    context: SignalContext,
    state: State,
    *,
    parameter=default,
) -> SignalResult:
    ...
```

`SignalResult` contains:

```python
SignalResult(
    selected: Sequence[str],
    scores: Mapping[str, float] | pandas.Series,
    state: JsonObject | None = None,
    diagnostics: JsonObject | None = None,
)
```

Rules:

- selected symbols MUST be unique and belong to the current eligible universe;
- selected scores MUST be finite;
- diagnostics MUST be JSON serializable;
- a returned state replaces the signal handler's previous state atomically;
- an exception commits neither output nor state.

Cross-sectional evaluation invokes this same signal function with one point-in-
time Context. Historical backtests invoke it on every scheduled decision event.

## 13. Schedule Contract

Built-in schedules are Python SDK value objects:

```python
Daily.at("close")
Weekly.last_trading_day(at="close")
Monthly.first_trading_day(at="open")
Monthly.last_trading_day(at="close")
```

Schedule values are interpreted by the core calendar. Strategy code MUST NOT
construct a separate wall-clock loop.

A custom schedule is a registered Python function:

```python
@schedule(id="custom_recompute")
def custom_recompute(calendar, session) -> bool:
    return calendar.is_month_end(session) or calendar.is_quarter_end(session)
```

The workbench displays a registered custom schedule as `custom`. The core still
controls session enumeration and event delivery.

## 14. Portfolio Contract

The canonical portfolio signature is:

```python
@portfolio(id="portfolio_id")
def portfolio_name(
    context: PortfolioContext,
    signal: SignalResult,
    state: State,
    *,
    parameter=default,
) -> PortfolioDecision:
    ...
```

`PortfolioDecision` may contain:

```python
PortfolioDecision(
    target_weights: Mapping[str, float],
    state: JsonObject | None = None,
    reason: str | None = None,
    diagnostics: JsonObject | None = None,
    constraints: PortfolioConstraintSet | None = None,
    constraint_data_version: str | None = None,
)
```

`constraints` carries the strategy-layer rule set into core verification; it
does not carry classification, benchmark, or return data supplied by strategy
code. The decision exposes the set's computed `constraint_set_sha256`, and the
runtime checks that hash when restoring a serialized decision. An optional
`constraint_data_version` is SHA-256 evidence from the optimizer, not proof that
the core's independently loaded data agrees. The serialized rule set and
diagnostics share the 64,000-byte portfolio evidence limit. Decisions without
these fields keep the prior behavior.

The strategy may choose weights, cash, and declared defensive assets. The core
MUST revalidate:

- finite and non-negative weights;
- selected/allowed membership;
- maximum single-name weight;
- gross and cash limits;
- availability of any defensive asset;
- consistency with the current portfolio snapshot.

Returning a target weight does not assert that a trade will fill.

SDK v1 also exposes `optimize_portfolio(...)` with explicit `equal_weight`,
`minimum_variance`, `risk_parity`, `hrp`, and `max_sharpe` methods. Every method
is long-only, honors `target_gross <= 1`, a single-name cap, and an optional
cash-inclusive turnover cap. `max_sharpe` MUST receive explicit expected
returns. Infeasible constraints, insufficient observations, and solver failure
MUST raise `PortfolioOptimizationError`; they MUST NOT silently select equal
weight. The returned `PortfolioOptimizationResult` records covariance repair,
dropped securities, observation count, convergence, risk contributions, and
expected turnover. The strategy still returns a `PortfolioDecision`, and the
core MUST repeat all hard membership and exposure checks.

`neutralize_factor_scores(...)` is the public point-in-time cross-sectional
residualization helper. Missing rows are excluded rather than imputed and its
result records fitted coefficients, sample size, exclusions, and fit quality.

### 14.1 Portfolio Constraints

> Status: implemented. Sections 14.1 to 14.8 define the constraint objects,
> input data, and calculation semantics; section 14.9 the optimizer interface;
> section 14.10 the core verification and result contract. Module ownership,
> data flow, and current limits are described in
> [Portfolio constraints architecture](13_PORTFOLIO_CONSTRAINTS.md).

Portfolio constraints extend the single-name, gross, cash, and turnover limits
above with three constraint kinds:

| Kind | Restricts | Example |
| --- | --- | --- |
| `group_weight` | Total weight of the securities in a group | Technology weight <= 30% |
| `benchmark_deviation` | Portfolio weight minus benchmark weight, per group or per security | Technology active weight within +/-5 percentage points |
| `risk_budget` | Share of total portfolio variance contributed by a group or security | Technology risk contribution <= 40% |

The following decisions apply to every kind:

- **Closed kind set.** A constraint is plain data: one of the three kinds above
  and its parameters. Strategy code chooses which constraints apply and their
  limits; it cannot register a constraint implemented in Python. Every
  constraint therefore has a known mathematical form for the optimizer and can
  be recomputed independently by the core.
- **Two layers, one type.** Constraints come from the project settings layer
  and the strategy layer (section 14.2). Both layers use `PortfolioConstraintSet`.
- **Hard constraints only.** Every constraint must hold within its numerical
  tolerance. SDK v1 has no soft constraints, penalties, or priority-ordered
  relaxation (section 14.6).
- **Core-sourced data.** Classification and benchmark data are loaded through
  the core data boundary at the decision date. A strategy never supplies the
  data that its own constraints are checked against.
- **Version evidence.** Every check records the constraint set hash and the
  data version it used.

### 14.2 Constraint Layers

| Layer | Declared in | Purpose | Checked by the core |
| --- | --- | --- | --- |
| `project` | `project.settings["portfolio_constraints"]`, frozen with the Run settings | Risk limits that strategy code cannot change | Always, whether or not the strategy declares any constraint |
| `strategy` | The `constraints=` argument of `optimize_portfolio(...)` inside `@portfolio`, recorded with the returned decision | Research intent, for example an industry-neutral variant of a signal | Yes, recomputed with core data |

The core checks the union of both layers. When both layers restrict the same
quantity, both checks run, so the effective limit is the stricter one. A
strategy-layer constraint cannot loosen a project-layer constraint. Constraint
IDs are unique within a layer, and checks report the pair `(layer, id)`.

The core MUST NOT accept a reported `passed` value from strategy output. The
decision records which strategy-layer set was used, by content hash; the
core loads its own data for the same decision date and recomputes every check.

### 14.3 Constraint Objects

`PortfolioConstraintSet`, `PortfolioConstraintData`, and `ConstraintCheck` are
exported from `alphalab.sdk.v1` and defined in `alphalab/sdk/v1/constraints.py`.
All three are frozen dataclasses whose canonical form is JSON. The field lists
below are normative; helper methods are not.

```python
PortfolioConstraintSet(
    constraints: Sequence[
        GroupWeightConstraint
        | BenchmarkDeviationConstraint
        | RiskBudgetConstraint
    ],
    schema_version: int = 1,
    tolerance: float = 1e-6,
)

GroupWeightConstraint(
    id: str,
    classification: str,              # for example "citics_2019:1"
    groups: Sequence[str] | None,     # None: each group separately
    lower: float | None = None,
    upper: float | None = None,
    missing_policy: str = "reject",   # or "unclassified_group"
    classification_max_staleness_days: int | None = None,  # None: no age limit
)

BenchmarkDeviationConstraint(
    id: str,
    benchmark: str,                   # framework index symbol, for example "000300.SH"
    classification: str | None,       # None: per-security active weight
    groups: Sequence[str] | None,     # None: every group or security
    max_abs_deviation: float,         # |w - b| limit
    max_staleness_days: int,          # age limit of the benchmark weights
    missing_policy: str = "reject",
    classification_max_staleness_days: int | None = None,
)

RiskBudgetConstraint(
    id: str,
    classification: str | None,       # None: per-security contribution
    groups: Sequence[str] | None,
    upper: float,                     # share of total variance
    risk_model: RiskModelSpec,
    missing_policy: str = "reject",
    classification_max_staleness_days: int | None = None,
)

RiskModelSpec(
    lookback: int,                    # sessions of returns ending at returns_through
    minimum_observations: int,
    estimator: str = "sample",        # SDK v1 supports only "sample"
)
```

Construction validates and fails on: IDs that are empty, start with `_`, or are
duplicated in the set; bounds that are not finite or lie outside `[0, 1]`
(deviation limits `(0, 1]`); `lower > upper`; a group constraint with neither
bound; a duplicated or empty `groups` entry; unknown `missing_policy` or
`estimator` values; a `classification` not of the form `<source>:<level>`;
a `classification_max_staleness_days` that is negative or set without a
`classification`;
`tolerance` outside `(0, 1e-4]`; an unsupported `schema_version`; and, when
deserializing, unknown fields or kinds. Booleans are not accepted as numbers.
Construction never clips or reorders values; integer limits are stored as
floats so that `1` and `1.0` produce the same hash.

`schema_version` versions the contract. A set's rule version is
`constraint_set_sha256`, the SHA-256 of its canonical JSON (sorted keys, no
insignificant whitespace, floats written with Python `repr`). Two sets with
the same constraints therefore share a hash wherever they are declared. An
unset `classification_max_staleness_days` is omitted from the canonical JSON,
so sets written before the field existed keep their hash.

```python
PortfolioConstraintData(
    as_of: date,                       # decision date
    classifications: Mapping[str, ClassificationSnapshot],
    benchmarks: Mapping[str, BenchmarkSnapshot],
    data_version: str | None = None,   # computed; a supplied value must match
    returns_through: date | None = None,  # last date with known returns; default as_of
)

ClassificationSnapshot(
    classification: str,
    effective_date: date,              # latest provider date <= as_of
    groups: Mapping[str, str],         # symbol -> group code
    source_version: str,
    symbol_dates: Mapping[str, date] | None = None,  # symbols whose code is older
)

BenchmarkSnapshot(
    benchmark: str,
    effective_date: date,              # latest weight date <= as_of
    weights: Mapping[str, float],      # symbol -> weight, fractions
    source_version: str,
)
```

`returns_through` is the last date whose returns are known when the decision
is made: `as_of` for a decision at the close, the previous day for a decision
at the open and for `FILL`/`REJECTION` handlers after an open execution, whose
same-day close is not yet known. It must not be later than `as_of`. Risk-budget
windows in the optimizer and in both core checks end on it. It describes the
decision time rather than the snapshots, so it is not part of `data_version`.

`ClassificationSnapshot` and `BenchmarkSnapshot` are constructed only by data
adapters, so they are importable from `alphalab.sdk.v1.constraints` but are not
part of the `alphalab.sdk.v1` facade, whose names are injected into every
strategy module.

The decision date belongs to `PortfolioConstraintData`, not to
`PortfolioConstraintSet`. A rule set is date-independent, so one project-layer
set applies to every rebalance and keeps one hash.

```python
ConstraintCheck(
    layer: str,                        # "project" | "strategy"
    constraint_id: str,
    kind: str,
    stage: str,                        # "optimizer" | "target" | "planned"
    subject: str,                      # group code or symbol
    actual: float | None,
    reference: float | None,           # pre-trade value, used by "improved"
    lower: float | None,
    upper: float | None,
    tolerance: float,
    slack: float | None,
    status: str,                       # "pass" | "fail" | "improved" | "not_evaluated"
    reason_code: str | None,
    message: str | None,
    constraint_set_sha256: str,
    data_version: str | None,
)
```

There is one `ConstraintCheck` per `(layer, constraint_id, subject, stage)`.
Slack is the distance to the nearest bound:
`slack = min(actual - lower, upper - actual)`, with a missing bound omitted.
A check passes when `slack >= -tolerance`. Status `improved` is assigned only by
the planned-weight rule in section 14.6. Status `not_evaluated` requires a
`reason_code`.

Serialized checks for one decision MUST fit the 64,000-byte bound used for
portfolio diagnostics. When per-security subjects would exceed it, the record
keeps every failing check plus the five smallest-slack passing checks for each
constraint, and records the count of omitted passing checks.

`constraint_check_record(checks)` in `alphalab/sdk/v1/constraints.py` produces
that record, and every component that stores checks uses it:

```python
{
    "checks": [...],                  # ConstraintCheck.to_dict() records, in input order
    "truncated": bool,
    "omitted_passing_checks": int,
    "omitted_by_constraint": [         # one entry per constraint with omissions
        {"layer": str, "constraint_id": str, "stage": str, "omitted": int},
    ],
}
```

Size is measured as the UTF-8 length of `json.dumps(record, sort_keys=True,
ensure_ascii=False)`, the same measure as portfolio diagnostics. Every check
whose status is not `pass` is kept; "for each constraint" means each
`(layer, constraint_id, stage)`, and ties in slack are broken by subject. If the
checks that must be kept exceed the bound by themselves, the function raises
`ValueError` instead of dropping evidence of a failure.

### 14.4 Input Data and Point-in-Time Rules

Constraint inputs reuse two existing runtime datasets and the existing
`DATA_REQUIREMENTS` keys; there is no separate constraint dataset.

| Input | Stored in | Declared with | Synced by the research recipe when |
| --- | --- | --- | --- |
| Industry classification | `rq.daily_factors`, field `"<source>:<level>"`, value = numeric group code | `DATA_REQUIREMENTS["daily_factors"]` | `CONSTRAINT_CLASSIFICATIONS` lists the identifier |
| Benchmark weights | `rq.index_components`, column `weight` | `DATA_REQUIREMENTS["index_components"]` | `INDEX_WEIGHTS = True` |
| Returns for risk budgets | `rq.bars` (adjusted close) | `DATA_REQUIREMENTS["bars"]` | always |

`constraint_data_from_frames(as_of, daily_factors=..., index_components=...)`
in `alphalab/sdk/v1/constraints.py` builds `PortfolioConstraintData` from those
loaded frames. It includes every loaded classification and every benchmark with
synced weights, not only those a particular rule set needs. Strategy code
obtains the result from `PortfolioContext.constraint_data()`; the target and
planned checks call the same function on the same frames. Equal frames and an
equal date therefore give equal data and an equal `data_version`. Project-layer
rules are declared outside strategy code, so the core adds the classifications
and benchmarks they name (`PortfolioConstraintSet.classifications` and
`.benchmarks`) to the data it loads.

Industry-level benchmark deviation needs the group of every benchmark member,
not only of the securities in the run's universe. The research recipe therefore
syncs classifications for the synced stocks and every member of
`INDEX_SYMBOLS` on each snapshot date. A classification backfill uses the
membership of the date it fills: for a date before the run's component sync,
the recipe requests that date's members from RQData, so a member that has
since left the index keeps its classification. The core loads the classification fields of benchmark
members outside the universe alongside the universe's daily factors.

**Industry classification.** A classification is identified as
`"<source>:<level>"`, for example `"citics_2019:1"`, and its groups are the
provider's numeric industry codes written as strings (`"62"`). Each symbol takes
its latest code on or before `as_of`; two rows for one symbol on that date
fail with `CONSTRAINT_DATA_DUPLICATE`, whatever their codes, so row order
never picks a group. The snapshot's effective date is the
latest of those dates, and `symbol_dates` records the date of every symbol
whose code is older (for example after a partial sync, or for a member that
has left the index). Entries equal to the effective date are dropped, so a
snapshot whose symbols share one date keeps the same `data_version` as one
without the field. Classifications have no age limit by default. A rule with
`classification_max_staleness_days` fails with `CONSTRAINT_DATA_STALE` when
the code of any security it groups (held, leaving, or a benchmark member of a
grouped deviation rule) is older than that many calendar days; securities in
`__unclassified__` have no code and are not checked. The recipe classifies at
month ends, so a limit should allow at least 35 days. The recipe calls
`rq.get_instrument_industry(symbols, source, level, date=snapshot_date)`, which
returns the classification in force on that date, at each index snapshot date
(the sync start, each calendar month end, and the sync end). Only `citics_2019`,
`citics`, and `gildata` are dated in RQData; Shenwan has only a current mapping.
`citics_2019` was published in December 2019, and its earlier values are
assigned retroactively by the provider. Classification rows are snapshots, so
the daily-factor gap check does not apply to them; instead, the sync fails
when the provider returns no row of a classification for a snapshot date.

The RQ instrument reference rows that carry an `industry` column are retrieved
at sync time and stamped with that retrieval date as `snapshot_date`. They
describe the present, not history, and MUST NOT serve as historical
classification data. In `illustrative` runs only, a current snapshot MAY be
used if every resulting check carries the reason code
`CURRENT_CLASSIFICATION_SNAPSHOT` and the Run records the warning; SDK v1 does
not implement this fallback yet.

Strategy code may name groups through its own constants. The `citics_2019`
level-1 codes are:

| Code | Industry | Code | Industry | Code | Industry |
| --- | --- | --- | --- | --- | --- |
| `10` | 石油石化 | `27` | 电力设备及新能源 | `40` | 银行 |
| `11` | 煤炭 | `28` | 国防军工 | `41` | 非银行金融 |
| `12` | 有色金属 | `30` | 汽车 | `42` | 房地产 |
| `20` | 电力及公用事业 | `31` | 商贸零售 | `43` | 综合金融 |
| `21` | 钢铁 | `32` | 消费者服务 | `50` | 交通运输 |
| `22` | 基础化工 | `33` | 家电 | `60` | 电子 |
| `23` | 建筑 | `34` | 纺织服装 | `61` | 通信 |
| `24` | 建材 | `35` | 医药 | `62` | 计算机 |
| `25` | 轻工制造 | `36` | 食品饮料 | `63` | 传媒 |
| `26` | 机械 | `37` | 农林牧渔 | `70` | 综合 |

For example:

```python
COMPUTERS, ELECTRONICS = "62", "60"  # citics_2019 level 1

TECH_CAP = GroupWeightConstraint(
    id="tech_cap",
    classification="citics_2019:1",
    groups=(COMPUTERS, ELECTRONICS),
    upper=0.30,
)
```

Level-2 and level-3 codes come from `rq.get_industry_mapping("citics_2019")`.

**Benchmark weights.** Benchmarks use the framework index symbol, for example
`"000300.SH"`. The recipe stores the official monthly weights from
`rq.index_weights(index, date=month_end)` on calendar month-end snapshots;
other snapshot dates carry membership only. The provider returns fractions,
which are stored unchanged. A benchmark's snapshot is the latest weighted
snapshot on or before `as_of`: the latest date on which any member has a
weight. Membership-only dates are skipped. So the weights used mid-month are those of the
previous month end, and around the June and December index reviews they can
list the previous members for a few weeks. A snapshot older than
`max_staleness_days` calendar days fails; with monthly weights, rules should
allow at least 35 days. Weights MUST be finite and non-negative and sum to
`1 +/- 1e-3`. Every member of the chosen snapshot MUST have a weight; a
missing one fails with `CONSTRAINT_DATA_INVALID` naming the member, and the
adapter never renormalizes. Benchmark members outside the strategy
universe keep their benchmark weight, so they contribute negative active
weight. Turning on `INDEX_WEIGHTS` does not add weights to dates synced
earlier; those dates need one sync with `FORCE = True`. When `INDEX_WEIGHTS`
requests a month-end snapshot, the sync fails before publishing if the
response is empty or leaves a member without a weight, or if a dated response
carries more than one date or a date after the snapshot date. An earlier date
is accepted, since a month end can fall on a non-trading day.

**Returns for risk budgets.** The core derives adjusted daily returns from the
loaded bars with `returns_from_bars(bars)`: simple returns of the adjusted
close, with a missing price leaving a missing return rather than a padded zero
(strategy code gets the same values from
`context.history("close", ...).pct_change(fill_method=None)`).
`estimate_risk_model(returns, symbols, risk_model, as_of=...)` returns the
covariance together with its diagnostics (window dates, complete and dropped
sessions, and whether a repair was applied); `risk_model_covariance(...)`
returns the covariance alone. The window is the last `lookback` sessions on or before
`as_of` (the constraint data's `returns_through` in the optimizer and the core
checks), chosen by date regardless of row order. Timestamps are reduced to
their date first, and returns MUST have one row per session date: two rows on
one date (09:30 and 15:00, say) fail with `CONSTRAINT_DATA_INVALID`. Within
that window, sessions
missing a return for any required symbol are dropped and are not replaced by
older sessions; fewer than `minimum_observations` complete sessions raise
`CONSTRAINT_DATA_MISSING`. The sample covariance is annualized and, when it is
not positive definite, its eigenvalues are raised to
`max(1e-10 * largest eigenvalue, 1e-12)`. The specification is part of the
constraint, so the optimizer and the core build the same covariance with this
function without reading each other's internals.

**Validation errors.** Snapshot construction rejects malformed, duplicated,
and future records. `validate_constraint_data(constraint_set, data, symbols)`
then checks that the data can evaluate every constraint for the securities
with non-zero weight. For grouped deviation constraints, it also checks the
benchmark members with positive weight. The first problem raises
`PortfolioConstraintError`, whose `code` is one of:

| Code | Condition |
| --- | --- |
| `CONSTRAINT_SPEC_INVALID` | The set fails construction-time validation |
| `CONSTRAINT_DATA_MISSING` | A required classification, benchmark, or return window is absent |
| `CONSTRAINT_DATA_FUTURE` | Any record has an effective date later than `as_of` |
| `CONSTRAINT_DATA_STALE` | A benchmark snapshot exceeds `max_staleness_days`, or a security's classification code exceeds `classification_max_staleness_days` |
| `CONSTRAINT_DATA_DUPLICATE` | A symbol appears twice in one snapshot, including two classification rows for one symbol on its latest date |
| `CONSTRAINT_DATA_INVALID` | Malformed symbols or dates, negative or non-finite weights, benchmark weights outside the sum band, or the reserved group assigned by a provider |
| `CONSTRAINT_DATA_VERSION_INVALID` | `data_version` does not match the snapshot contents |
| `UNCLASSIFIED_SECURITY` | A security with non-zero weight has no group and `missing_policy="reject"` |

Under `missing_policy="unclassified_group"`, securities without a group are
placed in the reserved group `__unclassified__`. A constraint can bound it
explicitly by naming it in `groups`, with both bounds. With `groups=None`
("every group"), the group is evaluated whenever a security is placed in it
(a held security in the core checks, a candidate in the optimizer), with the
upper bound only: a lower bound on every industry would otherwise force the
purchase of securities without a classification. A symbol belongs to
exactly one group within one classification snapshot.

### 14.5 Calculation Semantics

All quantities use the full weight vector being checked. The vector includes
current holdings that are leaving the portfolio and excludes cash. Let $w_i$ be
the portfolio weight, $b_i$ the benchmark weight, $G$ a group, and $\Sigma$
the covariance matrix.

| Kind | Quantity |
| --- | --- |
| `group_weight` | $W_G = \sum_{i \in G} w_i$ |
| `benchmark_deviation` | $D_G = \sum_{i \in G} w_i - \sum_{i \in G} b_i$, or $w_i - b_i$ per security |
| `risk_budget` | $RC_G = \dfrac{\sum_{i \in G} w_i (\Sigma w)_i}{w^\top \Sigma w}$ |

Benchmark deviation uses raw weights. Cash is not rescaled into the risky
portfolio, so holding cash counts as an underweight against a fully invested
benchmark. A deviation constraint is checked as
$-\text{max\_abs\_deviation} \le D \le \text{max\_abs\_deviation}$.

Risk contributions match the existing `risk_contributions` output of
`optimize_portfolio(...)`. They sum to one over risky holdings, and a single
contribution can be negative when it hedges the rest of the portfolio. When
$w^\top \Sigma w \le 10^{-20}$, risk-budget checks are `not_evaluated` with
`RISK_UNDEFINED`, and they fail. A book with no risky holdings (every weight
zero, all cash) needs no covariance: its risk-budget checks are
`not_evaluated` with `NO_RISKY_HOLDINGS` and do not fail the target or block a
plan, because with no risk there is no share to exceed. A security-level
budget then has no subject and produces no check. SDK v1 supports only upper risk budgets because lower bounds
on risk contributions make the feasible set non-convex.

**Worked example.** Three securities: `AAA` and `BBB` are in group `TECH`, and
`CCC` is in `FIN`. Annual volatilities are 30%, 25%, and 15%. Correlations are
0.6 (`AAA`, `BBB`), 0.2 (`AAA`, `CCC`), and 0.3 (`BBB`, `CCC`).

| Symbol | Group | Weight $w$ | Benchmark $b$ |
| --- | --- | --- | --- |
| `AAA` | `TECH` | 0.40 | 0.20 |
| `BBB` | `TECH` | 0.30 | 0.30 |
| `CCC` | `FIN` | 0.25 | 0.50 |
| cash | | 0.05 | |

- Group weight: $W_{TECH} = 0.70$. Under `upper=0.60`, slack is $-0.10$ and
  the check fails.
- Benchmark deviation: $D_{TECH} = 0.70 - 0.50 = +0.20$ and
  $D_{FIN} = 0.25 - 0.50 = -0.25$. Five percentage points of the FIN
  underweight come from cash.
- Risk budget: portfolio volatility is 18.90%. Contributions are 0.5795,
  0.3323, and 0.0882, so $RC_{TECH} = 0.9118$. Under `upper=0.40`, the check
  fails with slack $-0.5118$.

The shared three-security test fixture MUST encode this example, and the
constraint data, optimizer, and core verification tests MUST assert these
values.

### 14.6 Hard Constraints, Tolerance, and Infeasibility

`tolerance` absorbs solver and floating-point error only. It is not a business
band. A solution 0.5 percentage points over a 30% cap fails.

**Priorities.** SDK v1 defines priority as follows, and has no relaxation order:

- Every declared constraint is hard. None may be dropped or loosened to make an
  allocation feasible, and the optimizer never switches method.
- The project layer takes precedence over the strategy layer: both are always
  checked, so a strategy-layer rule can only tighten a project-layer rule.
- When the limits conflict, the adjustment options reported to the user
  (section 14.9) are ordered by the smallest change, measured in each limit's
  own units. They are advice; nothing is applied without the user changing the
  rules.

When no weight vector satisfies every hard constraint together with the gross,
single-name, cash, and turnover limits, optimization fails and reports the
conflicting constraints. It never drops a constraint silently. For example, a
current 40% technology weight, a 30% technology cap, and `max_turnover=0.05`
cannot all hold, because the cap needs at least 10 percentage points of
selling: the options are a 35% cap or a 10% turnover limit.

Execution can leave planned weights in violation even when the target weights
pass. Section 14.10 defines the full planned-weight rule. The agreed principle:
a planned vector passes when it satisfies every constraint, or when every
violated check is closer to feasibility than the pre-trade portfolio. For
example, the target cuts technology from 40% to 30%. A limit-down technology
stock allows only 4 percentage points of selling, so the plan reaches 36%. That
check gets status `improved` with `reference=0.40`. The plan executes rather
than leaving the portfolio at 40%. A planned vector that worsens any violated
check, or creates a new violation, is blocked.

Constraints are checked when the decision is made and when the execution plan
is formed. Weight drift between rebalances is not checked and is not a
violation.

### 14.7 Compatibility

`constraints` and `constraint_data` are optional keyword arguments of
`optimize_portfolio(...)`. Calls without them behave exactly as before, and the
existing `max_weight`, `target_gross`, and `max_turnover` arguments keep their
meaning. A project without `portfolio_constraints` settings has no
project-layer checks. Frozen historical Runs are never re-evaluated against
constraints.

### 14.8 Deferred Features

The following features are outside SDK v1 and require a new contract revision:

- user-defined groups, either a static `symbol -> group` mapping declared in
  source or groups computed at run time;
- soft constraints, penalties, and priority-ordered relaxation;
- lower bounds on risk contributions;
- intraperiod checks of weight drift.

### 14.9 Optimizer Interface

`optimize_portfolio(..., constraints=None, constraint_data=None)` accepts a
strategy-layer `PortfolioConstraintSet` and the `PortfolioConstraintData` from
`context.constraint_data()`, always together. Without them it behaves exactly
as before (section 14.7).

**Enforcement.** Every constraint becomes an inequality of the SLSQP problem:

| Method | How constraints apply |
| --- | --- |
| `minimum_variance`, `risk_parity`, `max_sharpe` | Added to the method's own objective |
| `equal_weight`, `hrp` | The unconstrained weights are computed first, then projected: the feasible weights closest to them in squared distance |

The existing single-name, gross, cash, and turnover limits, current holdings,
and exiting positions keep their meaning. Risk budgets use the covariance of
`estimate_risk_model` (section 14.4) over the dated returns passed in, before
any row is dropped. Returns passed for constraint-aware optimization must be
indexed by session date; rows after the constraint data's `returns_through`
are ignored, so at the open a strategy may pass history that includes the
current session and the optimizer still matches the core. Request one more
session of history than `lookback` if the window should stay full. Compute them as
`context.history(field, ...).pct_change(fill_method=None)` so they match the
core's `returns_from_bars`.

**Recheck.** The returned weights are checked with `evaluate_constraints`
exactly as the core will check them: the same weights, the same data, and risk
models estimated over the securities they hold. A failing check is never
returned as a result.

**Diagnostics.** On success, `diagnostics` adds:

| Key | Content |
| --- | --- |
| `constraint_checks` | `constraint_check_record(...)` of the checks, bounded to 32,000 bytes so the whole diagnostics fit a `PortfolioDecision` |
| `binding_constraints` | Passing checks within `BINDING_SLACK` (1e-4) of a bound: the limits that shape the allocation |
| `risk_models` | `estimate_risk_model` diagnostics: window, dropped sessions, covariance repair |
| `unclassified_symbols` | Securities placed in `__unclassified__`, by classification |

**Errors.** `PortfolioOptimizationError` is a `ValueError` with these fields;
`to_dict()` returns them as JSON:

| Field | Content |
| --- | --- |
| `code` | `INVALID_INPUT`, `INSUFFICIENT_HISTORY`, `COVARIANCE_INVALID`, `CONSTRAINTS_INFEASIBLE`, `SOLVER_FAILED`, or `SOLUTION_VIOLATES` |
| `conflicting_constraints` | Constraint ids, plus `max_weight`, `max_turnover`, or `target_gross` when those limits take part |
| `checks` | The failing checks, when the solution was checked |
| `solver` | SLSQP `status`, `message`, and `iterations` |
| `suggestions` | Adjustment options (below) |

Missing or invalid constraint data raises `PortfolioConstraintError` instead,
so data errors stay distinct from optimization errors.

**Infeasibility diagnosis.** When the solver fails or its solution fails a
check, a linear program gives each linear limit (single-name cap, group
weights, benchmark deviations, turnover) an elastic that lets it be exceeded,
and minimizes the total, in each limit's own units. A zero total means the
linear limits can hold together: the error is `SOLVER_FAILED`, naming any risk
budgets as possible conflicts because they are nonlinear and outside the test.
Otherwise the error is `CONSTRAINTS_INFEASIBLE`. Option 1 is the smallest
combined relaxation; each further option is the smallest relaxation that leaves
one limit of option 1 unchanged. Each suggestion records `option`,
`constraint_id`, `subject`, `bound`, `current`, `suggested` (rounded outward to
0.01 percentage point), `change`, and `sufficient`. None is applied.
Without risk budgets, every option of this diagnosis suffices on its own
(`sufficient: true`).
With risk budgets active, the options resolve the conflict among the linear
limits only: `sufficient` is false, and the message names the risk budgets that
were not checked.

**Gross capacity.** Before solving, the optimizer checks that the $n$
candidates can reach `target_gross` under the single-name cap: when
$n \times$ `max_weight` $<$ `target_gross`, no weights exist. It reports
`CONSTRAINTS_INFEASIBLE` with two options: raise `max_weight` to
`target_gross` $/ n$, or lower `target_gross` to $n \times$ `max_weight`. At
that boundary every candidate holds the same weight, so an option is
`sufficient: true` only when that equal-weight portfolio also meets
`max_turnover` and every active rule; `sufficient: false` means it was not
shown to be enough. With risk budgets active, both are `sufficient: false`.
Two stocks bought from cash with `max_weight` 0.4, `target_gross` 1 and
`max_turnover` 0 get two options (0.5 and 0.8), both `sufficient: false`:
either portfolio still has to trade.

**Risk-budget capacity.** Risk contributions sum to one. When a risk budget's
subjects cover every candidate, at most $n$ of them (those holding a
candidate) share that total, so an upper limit below $1/n$ cannot hold for any
weights. Before solving, the optimizer reports such a budget as
`CONSTRAINTS_INFEASIBLE` with a suggestion to raise its upper to at least $1/n$
(`sufficient: false`: necessary, but the other rules may still conflict). Two
stocks with each contribution capped at 45% fail here, since $2 \times 0.45 < 1$.

### 14.10 Core Verification and Results

For each new target decision, the core runs `verify_portfolio_constraints(...)`
against the project-layer set and the decision's strategy-layer set. It uses
classification and benchmark snapshots supplied by the core for that decision
date, plus a separately keyed covariance for each required `RiskModelSpec`. The
strategy's claimed diagnostics never establish that a check passed. Each
evaluation produces `ConstraintCheck` records with `stage="target"` and the
applicable layer, rule hash, and core data version. Every declared constraint
must produce a check, and every check must pass. Missing inputs, a mismatched
decision date or data version, undefined risk, and any failed check reject the
target before the decision is accepted. A cash-only target passes its risk
budgets (section 14.5, `NO_RISKY_HOLDINGS`).

**Inputs.** Before a run, the core adds the classifications and benchmarks of
the project-layer set to the data it loads and locks, so project rules work
even when strategy code declares nothing. The strategy worker and the event
engine each build a `ConstraintInputs` over the same loaded frames; both checks
use `constraint_data_from_frames` and `estimate_risk_models` through it, and
`PortfolioContext.constraint_data()` returns the same data the target check
uses, including `returns_through`, which the engine sets for each event. Risk
models cover the securities with non-zero weight in the vector being checked.

**Target check failure.** A failing target check, or missing or invalid
constraint data, fails the run. Continuing with another portfolio would
present a result that the strategy did not choose. The error carries
`details`: the violation record (`code`, `stage`, `as_of`, and the bounded
checks) or the `PortfolioConstraintError`/`PortfolioOptimizationError`
fields. The job keeps them as `error_code` and `error_details`, and preview
returns them in the HTTP error detail.

**Planned-weight rule.** After liquidity, cash, and transaction-cost
adjustments, the core checks the executable holdings against the pre-trade
book on the execution date's data. Executable holdings are fractions of the
pre-trade NAV that sized the orders. Costs shape those quantities; the later
charge to cash scales every weight alike, like price drift, and is not itself
a violation. Otherwise a plan whose target sits on a bound would be blocked by
its own commission. Risk windows end on the last return known when the orders
execute: the previous session for an open execution, the execution date for a
close execution. Both books report the same subjects: groups come from every
security held before or after the trades, so a sector, or `__unclassified__`,
that only one book holds is checked at zero weight in the other.

| Planned check | Result |
| --- | --- |
| Every check passes | Booked |
| A check still fails but is strictly closer to feasibility than before the trades (beyond `tolerance`) | Booked; the check has status `improved` and `reference` set to the pre-trade value |
| Any check is worse, unchanged while failing, or newly failing | The plan is not booked: holdings, cash, and entry prices stay at their pre-trade state, every attempted trade is recorded with rejection reason `portfolio_constraint`, and the run continues with warning `PORTFOLIO_CONSTRAINT_BLOCKS` |

Blocking uses the engine's ordinary rejection path; there is no separate
ledger. Missing execution-date data fails the run. When both books are cash
(an account that starts in cash and cannot trade), the plan is checked like any
other: its risk-budget checks are `NO_RISKY_HOLDINGS`, nothing is blocked, and
the unfilled orders take the ordinary rejection path.

**Recording.** Each accepted decision's event carries `portfolio_constraints`.
Session events and the `fill` and `rejection` events that follow an execution
are all recorded, so a target returned by a fill or rejection handler keeps
its evidence. The record holds
`stage`, `as_of`, `data_version`, `returns_through`, `constraint_set_sha256` for both layers,
benchmark snapshot dates, the bounded checks, `binding`,
`unclassified_symbols`, and `risk_models`. Each execution audit row carries the
planned evidence and `plan_blocked`; a blocked plan keeps the full evidence
of the check that blocked it (data version, `returns_through`, rule hashes,
risk models) together with the failure. For every distinct `data_version`, the
engine rebuilds the data from its own frames and compares versions; a different
rebuilt version is listed in `data_version_mismatches` with warning
`PORTFOLIO_CONSTRAINT_DATA_MISMATCH`. `run_diagnostics.portfolio_constraints`
summarizes the rule hashes, check counts by status, planned plans passed,
improved, and blocked, blocked plan dates, binding limits, unclassified
securities, covariance repairs, and the number of data versions verified.

A Run records data versions, not copies of the data. Anyone can rebuild the
data for a check's `as_of` from the same runtime store with
`constraint_data_from_frames`, confirm the `data_version`, and re-run the check.
After the store is updated, a rebuilt version that differs is detected, not
substituted. Keeping the original data restorable across store updates is the
job of the research data snapshots and manifests in issue #15, which share
unchanged data between runs; a Run does not store its own copy.

**API and workbench.** The backtest summary includes the run summary and
`portfolio_constraint_rejection_count`. `GET /backtests/{id}/events?kind=constraints`
pages the decision evidence and planned checks in the order they happened: by
date, and within a date the open execution, the handlers that follow it, the
open decision, then the same for the close. `order=desc` pages newest first;
the validation workbench uses it to show the most recent evidence of both
stages. Rule and data
fingerprints are returned unredacted as public audit identifiers. The strategy
workbench preview shows the target evidence, or the failure with its
adjustment options; the validation workbench shows the run summary, recent
evidence, and, for a failed job, the structured failure. A risk service can
read the same JSON from these endpoints.

## 15. Event and Stateful Policy Contract

SDK v1 is event driven. At minimum the runner exposes:

```python
Event.SESSION_OPEN
Event.SESSION_CLOSE
Event.DECISION
Event.FILL
Event.REJECTION
```

One handler MAY be registered for each event key:

```python
@on_event(Event.SESSION_CLOSE, id="daily_risk_control")
def daily_risk_control(
    context: StrategyContext,
    state: State,
) -> PortfolioDecision | None:
    ...
```

Returning `None` means no target change. Returning a decision replaces the
current desired target, subject to core validation and execution.

There is at most one handler per event key in v1. Complex behavior belongs in
helper functions called by that handler; v1 does not define ambiguous handler
priority or merge semantics.

Handlers receive actual portfolio and fill state. A failed or rejected order is
reflected through subsequent Context snapshots and events. Strategy code MUST
NOT assume that a target was filled merely because it was returned.

## 16. State Contract

`State` is one shared JSON object persisted by the core between events.

State values MUST be composed only of:

- `null`
- booleans
- finite numbers
- strings
- lists of supported values
- dictionaries with string keys and supported values

DataFrames, Series, functions, classes, database objects, open files, and Python
pickles are forbidden state.

One project strategy has one shared `State`. Signal, portfolio, and event
handlers receive the same event-local working copy in deterministic execution
order, so a daily protection handler can set a lock that the next monthly signal
reads. An entrypoint MAY return a replacement state in its result. In-function
mutations are not committed until the complete event succeeds. On validation
failure or exception, neither the event's state nor its decisions are committed.

The implementation MUST bound serialized state size and include state hashes in
run diagnostics.

## 17. Execution Contract

The canonical execution signature is:

```python
@execution(id="execution_id")
def execution_name(
    context: ExecutionContext,
    decision: PortfolioDecision,
    *,
    parameter=default,
) -> ExecutionPolicy:
    ...
```

`ExecutionPolicy` may declare supported assumptions and intents, including:

- next-session open or close activation;
- commission and slippage assumptions;
- volume/amount participation limits;
- market-impact parameters;
- ordered fallback candidates;
- supported target-weight order intent.

The core owns order creation, valid-price checks, stop/suspension handling,
limit-up/limit-down behavior, cash, fills, fees, accounting, and broker
authorization. Returning an `ExecutionPolicy` MUST NOT bypass those controls.

The optional execution-state fill signature is:

```python
@execution_data_fill(id="fill_missing_market_state")
def fill_missing_market_state(
    context: ExecutionContext,
    rows: pandas.DataFrame,
    *,
    main_board_limit_rate: float = 0.10,
    star_market_limit_rate: float = 0.20,
    chinext_limit_rate: float = 0.20,
    etf_limit_rate: float = 0.10,
    ipo_unlimited_sessions: int = 5,
) -> pandas.DataFrame:
    ...
```

The function contains the project's actual Python for filling missing
`is_suspended`, `limit_up`, and `limit_down` values. It returns the same rows
directly; there is no decision wrapper or hidden policy branch. The core rejects
changes to known values, row identity, other market fields, or row count. The
shipped function derives limit prices from the previous trading day's
unadjusted `raw_close`, reads point-in-time asset type, `is_st`, and listing
dates, and keeps board, ETF, ST-rule-change, and stock IPO-session rules as
editable keyword-only defaults. For a known no-limit stock IPO session it sets
both limit columns to zero.

The engine compares those unadjusted limits only with the matching unadjusted
execution field (`raw_open` for open activation and `raw_close` for close
activation). Adjusted `open`/`close` remain the research and accounting series;
mixing an adjusted execution field with an unadjusted price limit is invalid.

New broker order types or data feeds require an explicit SDK/core capability.
Arbitrary Python cannot create capabilities the core does not expose.

### 17.1 Event Ordering

For each event timestamp, the runner MUST use this order:

1. core builds one point-in-time Context and one working State copy;
2. when a registered signal schedule is due, run `@universe`, required
   `@factor` dependencies, `@signal`, then `@portfolio`;
3. run the single `@on_event` handler registered for the current event key;
4. a non-`None` event-handler decision replaces the base portfolio decision;
5. run `@execution` for the final decision;
6. validate all outputs, then atomically commit State and desired targets;
7. at the policy's permitted later event, run `@execution_data_fill` for actual
   order rows when the project defines it;
8. the core validates the returned state frame and creates or rejects fills.

If the signal schedule is not due, the base desired target is the previously
committed target. Returning `None` from the event handler preserves it.

## 18. Determinism and Side Effects

For reproducible research, strategy code SHOULD be a pure function of:

- the provided Context;
- declared parameters;
- persisted State;
- the frozen runtime environment.

Strategy code MUST NOT rely on wall-clock time, mutable module globals, hidden
local files, ambient environment variables, or unseeded randomness as part of a
reproducible result.

In trusted-local mode the SDK cannot technically prevent file, network, or
subprocess access. Static review, explicit execution approval, process timeout,
bounded output, and environment fingerprinting remain required. The product
MUST describe trusted-local code accurately and MUST NOT call it sandboxed.

## 19. Validation Pipeline

Saving a strategy revision requires all of these checks:

1. parse every source unit and verify its boundary;
2. deterministically assemble the complete module;
3. verify `SDK_VERSION`;
4. build the decorator registry;
5. verify required entrypoints and uniqueness;
6. verify supported signatures;
7. validate literal metadata and parameters;
8. resolve registered dependencies and reject cycles;
9. compile the complete module;
10. run bounded contract probes with synthetic Contexts;
11. compute the assembled source SHA-256 and package manifest.

The assembled runtime provides every public name in `alphalab.sdk.v1` through
an explicit stable prelude. A factor unit therefore does not depend on a
decorator import in `strategy.py`; any non-SDK dependency used by a factor MUST
be imported inside that factor function. All checks complete before any source
unit or revision is written.

Runtime boundary validation repeats on every entrypoint output. Static
validation never substitutes for output validation.

Warnings for file, network, subprocess, dynamic execution, global state, or
machine-clock access MUST be visible before trusted-local execution. A warning
does not convert trusted-local execution into a sandbox.

## 20. Evaluation Semantics

Every research operation loads one immutable StrategySourcePackage:

| Operation | Entrypoint |
| --- | --- |
| Factor snapshot | selected `@factor` at one as-of event |
| Single-factor history | selected `@factor` over scheduled PIT events |
| Factor research | selected `@factor`, next-session open forward returns, fixed evidence report |
| Signal cross-section | `@universe`, dependencies, selected `@signal` |
| Portfolio preview | signal followed by `@portfolio` and applicable event handler |
| Execution preview | portfolio decision followed by `@execution` |
| Execution-state fill | actual order rows passed through `@execution_data_fill` |
| Backtest | full event loop over the same module |

The operation result MUST record the package hash and invoked entrypoint IDs.
An evaluation MUST NOT copy or translate a function into an alternate runtime.
Factor research MUST use the first open strictly after each close-time signal,
retain missing pairs as missing, report Rank IC/ICIR/Newey-West/bootstrap,
1/3/6-period decay, quantile and long-short returns, coverage, turnover, and a
chronological 70/30 split, and mark fewer than 24 valid cross-sections as
`insufficient`.

## 21. StrategySourcePackage and Persistence

Saving a draft creates an immutable package containing:

```text
project id
strategy revision
exact strategy.py and factors/*.py authoring units
deterministically assembled complete Python source
assembled source SHA-256
SDK version
compiler/validator version
registered entrypoint manifest
literal parameter snapshot
declared runtime dependencies
runtime environment fingerprint
created timestamp
parent revision
```

Current authoring source may be replaced, while a saved revision is immutable.
A successful save replaces the affected source units and creates at most one
new revision in the same transaction. A failed validation or probe leaves both
the authoring source and revision unchanged; no persisted dirty intermediate
version is created.

A Run freezes:

```text
StrategySourcePackage identity and hash
data profile and data snapshot fingerprints
requested entrypoint or full-backtest operation
run parameters and date range
event/state/output diagnostics
returns, fills, holdings, attribution, and artifacts as applicable
```

Reports cite the frozen Run, not the project's later draft or revision.

## 22. Workbench Contract

The target user-facing boundaries are:

| Surface | SDK source owned |
| --- | --- |
| Project/Data | project metadata and the separate acquisition recipe |
| Factor Research | persistent `factors/*.py` units and their tests |
| Strategy | `strategy.py`: `@universe`, `@signal`, `@portfolio`, `@on_event`, `@execution_data_fill`, `@execution` |
| Validation | assembled-source inspection, immutable revision selection, evaluations, backtests |
| Report | saved Run artifacts and provenance |

The `strategy.py` editor MAY be available from Strategy and Validation. A
source-unit save always updates the project draft, reparses the assembled module
for every workbench, and invalidates stale results.

Validation MAY edit a new draft based on the selected revision. It MUST NOT
mutate the source attached to an existing Run.

Python Lab is not a separate authoritative strategy lifecycle. A scratch editor
MAY exist, but saving useful code inserts it into the canonical project source
and follows the normal revision workflow. No candidate/promotion object is
required for ordinary authoring.

The Strategy surface projects a recognized `context.combine_factors(...)` call
as the multi-factor selector: factor membership, signed direction/weight, and
normalization. Applying the form changes that call in the same signal function;
single-factor tests, cross-sectional previews, and backtests continue to invoke
the registered Python factor functions from the same revision.

The Factor surface lists both factors already registered in the project and the
built-in Python template catalog. Installing a template is a confirmed draft
write and is unavailable while the browser has unsaved source edits, preventing
one editor save from overwriting another.

## 23. Codex and Agent Contract

Codex and published Agents edit the same project draft as the workbenches.

They MUST:

- create every new project by copying `sdk-v1-default`, which initializes
  `recipe.py`, `strategy.py`, `factors/*.py`, and `validation.py`; Agent create
  requests carry neither a project-template selector nor a complete module;
- install or instantiate factor templates before changing their parameters or
  function body, and limit recipe/validation writes to template operations;
- inspect the current source-unit inventory, relevant unit, assembled
  inspection, and revision before editing;
- use CST-aware source operations or replace an explicitly identified function;
- never patch a generated number by global text matching;
- preserve unrelated custom code and comments;
- validate after each source mutation;
- obtain explicit confirmation before saving, executing, or deleting;
- report only the resulting revision, changed files, validation summary, and
  compact manifest for a normal write;
- never claim that trusted-local Python is sandboxed.

Agent tools SHOULD be generated from the backend OpenAPI contract rather than
hand-maintaining duplicate request schemas and confirmation semantics.

## 24. Full ETF Rotation Example

The following abbreviated module shows how a monthly selector and daily
stateful protection share one SDK source:

```python
from alphalab.sdk.v1 import (
    Event,
    ExecutionPolicy,
    Monthly,
    PortfolioDecision,
    SignalResult,
    UniverseResult,
    execution,
    factor,
    on_event,
    portfolio,
    signal,
    universe,
)

SDK_VERSION = 1

ETF_POOL = ("510300", "512100", "513100", "511260")
DEFENSIVE = "511260"


@universe(id="major_etfs")
def major_etfs(context):
    return UniverseResult(symbols=ETF_POOL)


@factor(id="momentum")
def momentum(context, *, window: int = 20):
    close = context.history("close", window=window + 1)
    return close.iloc[-1] / close.iloc[0] - 1


@signal(
    id="monthly_top1",
    schedule=Monthly.last_trading_day(at="close"),
)
def monthly_top1(context, state, *, top_n: int = 1):
    if state.get("locked_until_month_end"):
        state["locked_until_month_end"] = False
    scores = context.factor("momentum", window=20).drop(labels=[DEFENSIVE])
    selected = list(scores.nlargest(top_n).index)
    return SignalResult(selected=selected, scores=scores, state=state)


@portfolio(id="top1_or_bond")
def top1_or_bond(context, signal, state):
    target = signal.selected[0] if signal.selected else DEFENSIVE
    return PortfolioDecision(target_weights={target: 1.0}, state=state)


@on_event(Event.SESSION_CLOSE, id="daily_protection")
def daily_protection(context, state):
    holding = context.portfolio.primary_holding
    if holding is None or holding.symbol == DEFENSIVE:
        return None

    state["peak_return"] = max(
        float(state.get("peak_return", 0.0)),
        float(holding.return_since_entry),
    )
    close = context.history("close", symbols=[holding.symbol], window=100)
    below_ma100 = holding.close < float(close[holding.symbol].mean())
    profit_lock = (
        state["peak_return"] > 0.20
        and state["peak_return"] - holding.return_since_entry > 0.08
    )
    if below_ma100 or profit_lock:
        state["locked_until_month_end"] = True
        return PortfolioDecision(
            target_weights={DEFENSIVE: 1.0},
            state=state,
            reason="ma100_gate" if below_ma100 else "profit_lock",
        )
    return None


@execution(id="next_open")
def next_open(context, decision):
    return ExecutionPolicy(
        activation="next_session_open",
        commission_rate=0.00025,
        slippage_rate=0.0002,
    )
```

The public names and semantics in this contract are normative for v1. Any
pre-cutover correction MUST update this document, tests, workbench parsers,
runner, and Agent schemas together. After cutover they are versioned API.

## 25. Core-Owned Boundaries

No SDK v1 strategy may override these core responsibilities:

- point-in-time data visibility and fundamental availability dates;
- session calendar and event ordering;
- symbol existence, listing, delisting, and stale-data checks, including a
  zero-value write-off for a held instrument on its delisting date;
- valid price and positive-volume checks;
- suspension, price-limit, and liquidity handling;
- next-period alignment and fill creation;
- cash, commission, slippage, impact, and accounting;
- finite output, membership, concentration, and gross-exposure gates;
- durable state, Run, Artifact, report, and provenance storage;
- paper/live environment separation;
- broker connection and order authorization.

The SDK may expose supported options and the bounded `@execution_data_fill`
hook for these systems. It cannot replace their implementation or bypass their
post-fill validation.

## 26. Error Contract

Internal SDK diagnostics MUST retain:

- strategy revision and source hash;
- entrypoint ID;
- event/as-of time;
- contract phase (`parse`, `register`, `input`, `execute`, `output`, `state`);
- a bounded traceback for custom Python failures;
- whether any state or output was committed.

Agent- and user-facing errors MUST instead return a stable error code, bounded
safe summary, relevant phase/entrypoint fields, and an internal log reference.
They MUST NOT expose absolute server paths, release directories, environment or
source hashes, or tracebacks. Stable backtest runtime codes include
`MISSING_DELISTING_SETTLEMENT`, `INSUFFICIENT_MARKET_STATE`, and
`NO_TRADABLE_CANDIDATES`.

Preflight MUST NOT reject a run merely because an unrelated full-universe
symbol/date has incomplete execution state. If at least one candidate has
complete state, partial coverage is returned as the structured warning
`PARTIAL_MARKET_STATE` and the job may be queued. Missing state does not alter
the signal universe. When an actual order is activated, the frozen project's
optional `@execution_data_fill` Python runs first; any suspension or price-limit
state that remains missing is treated as non-tradable. A validated paired zero
means that the session is known to have no price limit and therefore skips only
the limit-price check. The result retains
bounded fill/exclusion counts and samples. Missing execution state for every
actual order can therefore complete as a zero-trade result with explicit warnings;
`INSUFFICIENT_MARKET_STATE` is reserved for a required runtime dataset or field
with no usable coverage at all.

Background job reads and frozen result summaries MUST expose one compact
top-level contract. It always includes `warnings`, `research_valid`,
`research_invalid_reasons`, `execution_fidelity`, `attempted_trade_count`,
`successful_trade_count`, `execution_data_fill_count`,
`synthetic_state_count`, `market_state_rejection_count`,
`suspension_rejection_count`, `limit_up_rejection_count`,
`limit_down_rejection_count`, `capacity_rejection_count`, and
`cash_rejection_count`; callers do not unwrap a second result-summary object.
Each synthetic value in the full execution audit records whether it came from
the provider, project `strategy_fill`, or an explicit engine fallback. While a job has no result,
`research_valid` is `null` and all counters are zero. A wait endpoint MUST hold
one request for no more than 30 seconds and return when the persisted status
changes or the timeout expires.

`research_valid` MUST be false when execution state is missing, the same exit
repeatedly fails, or the actual portfolio remains materially different from
the requested target across rebalances. `PERSISTENT_EXIT_FAILURE` and
`LOW_EXECUTION_FIDELITY` are stable invalid-reason codes. A single aggregate
success-rate threshold is not sufficient because an unfilled exit is more
material than an ordinary partial buy.

Each signal evaluation MAY use the complete in-memory score vector while the
backtest is running, but a frozen Run stores only compact per-rebalance
evidence: universe/scored/selected counts, coverage, selection turnover, and
rank IC measured to the following signal date. The score vector MUST NOT be
stored in summary diagnostics. Analytics for SDK Runs MUST consume this native
evidence before considering a read-only legacy stage-output fallback. Fewer
than three paired securities MUST return `INSUFFICIENT_CROSS_SECTION`, not a
misleading claim that only one signal period exists.

Return annualization MUST be selected from the frozen return index's observed
calendar cadence. Signal or rebalance frequency describes decision timing and
MUST NOT be reused as the return frequency. Portfolio limits for SDK analytics
MUST come from the parsed frozen `@portfolio` keyword defaults before any
legacy settings fallback.

User exceptions fail the current operation. The runner MUST NOT silently fall
back to an older revision, default factor, demo profile, previous output, or
alternate implementation.

## 27. Acceptance Criteria

SDK v1 is complete only when all of these are demonstrated by automated tests:

1. Changing a recognized form parameter changes one Python syntax node and the
   saved source hash.
2. A `strategy.py` or factor-unit edit reparses into forms where recognizable
   and displays `custom` elsewhere without losing source.
3. Clicking a data field or factor inserts valid SDK Python at the cursor.
4. Factor snapshot and historical factor evaluation invoke the same saved
   factor function.
5. Signal cross-section and backtest invoke the same saved signal function.
6. Stateful daily rules receive deterministic prior State and actual portfolio
   snapshots.
7. A rejected fill does not appear as a completed position change.
8. Future data cannot be retrieved through any Context method.
9. Invalid weights, symbols, state, and non-finite outputs fail at the core
   boundary.
10. A Run remains reproducible after the project draft changes.
11. Workbench, Codex, backend, and Agent use one assembled source revision and
    hash while editing the same persistent source units.
12. No active expression, Lab, or legacy pipeline runtime can produce a second
    authoritative result.

## 28. Cutover Requirements

The implementation should proceed behind focused development branches, but the
product cutover is atomic at the public contract level:

1. implement `alphalab.sdk.v1` and its event runner;
2. implement CST source inspection and edits;
3. adapt every workbench to the canonical project source;
4. route factor, cross-section, preview, and backtest operations to the SDK
   runner;
5. expose an explicit template-component migration that creates a new editable
   project revision without modifying any historical frozen revision;
6. retain old saved BacktestRuns as read-only frozen records;
7. remove current active factor-expression, three-stage authoring, and Python
   Lab promotion branches;
8. update API schemas, Conexus tools, prompts, docs, and contract tests in the
   same cutover.

The final system MUST NOT keep deprecated active tool names, hidden runtime
fallbacks, or parallel authoring paths for convenience.
