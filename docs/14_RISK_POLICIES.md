# Risk policies, paper-trading enforcement, and holdings risk

This document describes the paper-trading risk layer added for issue #20. It
covers the versioned rulebook, the single evaluation every order passes through,
the audit trail, and the holdings risk analysis. Everything here is paper-only:
no broker connection, no live orders, and no trading authority for an Agent.

## Rulebooks are versions, never edits

A policy is one immutable version of an account's rulebook
(`alphalab/execution/risk_policy.py`). Changing a limit appends version *n+1*
with a reason and an author; the earlier version stays readable, so an evaluation
recorded months ago can still name the rules it was judged by.
`ResultStore.save_risk_policy` refuses a write that would change an existing
version's content, and the only accepted no-op is re-inserting identical content.

Two tables hold this:

| Table | Holds |
| --- | --- |
| `risk_policies` | One row per `(policy_id, version)`: the limits, the pause rules, the reason, the author, the timestamp |
| `risk_policy_activation` | Which policy version one account, and optionally one strategy, follows now |
| `risk_preview_claims` | One row per approval that has actually been applied, with the account revision it was judged against |

Every account owns its own document, named `account:<account_id>`, and every
strategy override owns `strategy:<strategy_id>`. Two accounts can therefore both
publish "version 2" without colliding, and one account's history never absorbs
another's. Only the account document is seeded automatically; a strategy document
is created when someone publishes an override. That override then replaces the
account policy for that strategy without touching it:
`ResultStore.active_risk_policy(account_id, strategy_id)` looks for the strategy
row first, then the account row.

A database seeded before this naming existed keeps resolving its `default`
activation; the first publish starts the account's own chain from the rules in
force at that moment, and the old rows stay readable.

### Limits

| Field | Meaning | Baseline |
| --- | --- | --- |
| `max_order_value` | Largest notional of a single order | 100,000 |
| `max_order_weight` | Largest single order as share of equity (`1.0` = non-binding) | 1.0 |
| `max_position_weight` | Largest resulting weight of one position | 1.0 |
| `max_gross_exposure` | Largest resulting sum of position weights | 1.0 |
| `min_cash_weight` | Cash that must remain after the orders | 0.0 |
| `max_turnover` | Largest turnover of one pass, as share of equity | 2.0 |
| `max_participation` | Largest order as share of average daily volume (`null` disables) | 0.10 |
| `volume_lookback_days` | Trading days behind the volume average | 20 |
| `max_price_age_days` | Largest accepted age of the price date (`null` disables) | null |

`min_cash_weight` and `max_gross_exposure` are independent bounds, not shares of
one budget: an 80% invested / 20% cash portfolio satisfies both a 10% cash floor
and a 100% exposure cap. Each bound is checked on its own.

`max_price_age_days` is the data-quality rule: when set, an order is refused if
the snapshot's price date is older than the limit, with a message naming the age
and the date. A missing, unreadable or future-dated price date is a **warning**
(`price_date_unknown`) instead of a guessed age. The rule is off by default, so
enabling it is a recorded policy change rather than a silent one: the bundled
sample ends before the current date, and turning it on would (correctly) stop
trading on stale data.

The baseline is deliberately non-binding for the limits that did not exist
before, so deploying the policy does not silently refuse portfolios that used to
work. Tightening a limit is a recorded act with a reason.

### Pause and resume

`PauseRules` decides when trading stops and what has to happen before it resumes:
a daily loss limit (default 3%), a drawdown limit (default 15%), an optional
automatic resume level (default 10%), an optional waiting period, and a
`requires_manual_resume` flag (default true, so only an explicit request clears
the pause). The breach is blocking even before the pause is stored, and the
resume decision is evaluated from the rules and the stored pause start — never
from a flag the caller supplies.

The drawdown is measured against a high-water mark anchored at the account's
**initial equity** as well as its recorded NAV and current equity. Without that
anchor, a loss since inception would read as zero before the first NAV row and
the drawdown rule could never fire — a fail-open. Deposits and withdrawals are
not modelled: the paper account has none, so the initial equity is a sound
baseline.

The account row carries the state: `status`, `paused_at`, `pause_reason`, and
`resume_reason` / `resumed_at` after an explicit resume.

### Transition windows

Tightening a state limit can leave an account in breach: publishing a 20% cash
floor while the account holds 15% does not move a single share. The account must
not be frozen for that — but it must not be allowed to drift further either.

`TransitionRules` adds a dated window to one policy version:

| Field | Meaning |
| --- | --- |
| `enabled` | Off by default; a rulebook without a window blocks every breach |
| `until` | Last day the window applies, inclusive (`YYYY-MM-DD`) |
| `mode` | `not_worse`: a pre-existing breach may stay level or shrink, never grow |

During the window the evaluator labels each state breach `pre_existing`, compares
the current value with the projected one, and:

* **allows** a trade that keeps the breach level or shrinks it — as a *warning*
  naming the window, not as a silent pass;
* **still blocks** a trade that enlarges the breach, with a message that says the
  window only permits non-worsening trades;
* **never relaxes a flow limit**: order value, turnover and liquidity describe an
  order, not a state, so they stay hard even inside a window;
* **never relaxes a pause**: a loss rule demanding a pause still blocks.

Concentration is checked **per symbol**, not on the largest weight alone. A trade
may not move the breach to another name: if position A was the breached one and
improves while position B rises above the limit, the trade is refused. Otherwise a
window could hide a new breach behind a stable aggregate.

After `until`, the rule blocks as before with no action needed: the window is a
property of the immutable policy version, so it expires on its own and cannot be
extended without publishing a new version with a reason.

The limitation is deliberate and visible: the evaluator only runs on a proposal.
An account can sit still, or drift with prices, without any check. The window
therefore has an end date; it is a remediation period, not a permanent exemption.

### Publish-time impact

`POST /api/paper/risk/policy` never refuses a publication because the account is
already in breach — that would make it impossible to tighten the rule precisely
when it is needed. Instead the response carries an `impact` block computed against
the account as it stands now:

```json
{"evaluated": true, "would_block_trades": true,
 "limits": {"min_cash_weight": {"current": 0.15, "limit": 0.20, "breached": true},
            "max_gross_exposure": {"current": 0.85, "limit": 1.0, "breached": false},
            "max_position_weight": {"current": 0.85, "limit": 1.0, "breached": false}},
 "breaches": [{"rule": "min_cash_weight", "current": 0.15, "limit": 0.20}]}
```

Only state limits are compared; a limit that describes a future order cannot be
judged without one. When the account has no usable equity the block says
`evaluated: false` with a reason instead of guessing.

### Dry runs and the compliance snapshot

`POST /api/paper/risk/policy/preview` accepts the same payload as publishing,
validates it the same way, and returns the proposed version plus the impact —
without saving a policy version. `persisted: false`, and the version history is
unchanged. This is how a reviewer asks "what would this rule do?" before making
it the rule.

`GET /api/paper/risk/compliance` answers "does the account comply right now?"
with the same state-limit comparison plus the pause state and the active
transition window. It is a **snapshot, not a monitor**: it judges no order, and
flow limits need an order to be evaluated, which the response says in its
`note`. Without equity it reports `evaluated: false` rather than a verdict.

### Comparing two rulebooks on the same proposal

`POST /api/paper/risk/policy/compare` goes one step further than the impact: it
takes the orders the current signal would produce and judges them **twice** —
under the rulebook in force and under the proposed one. The response names the
differences: whether the verdict flips, which rules are newly blocking, and which
are newly allowed.

Nothing is written: no policy version, no snapshot, no evaluation. The account is
read with fresh prices into a read-only snapshot, so a reviewer can answer "what
would this change do to this proposal?" without touching the account or the audit.

## Audit retention

The audit grew with every preview refresh and nothing pruned it. That is now an
explicit, conservative command rather than an automatic job:

```text
python scripts/prune_paper_risk_audit.py --older-than-days 180          # dry run
python scripts/prune_paper_risk_audit.py --older-than-days 180 --apply  # delete
```

Guarantees, enforced in one transaction:

* an evaluation named by an order is **never** deleted — it explains a fill that
  happened;
* a snapshot named by a surviving evaluation stays;
* preview claims are kept: they are the double-execution guard, not an audit log;
* without `--apply` the command only prints what it would delete.

## One evaluation behind every door

`alphalab/execution/risk_guard.py` exposes `evaluate(policy, snapshot, orders)`.
The manual order door, the rebalance preview and the rebalance execution all call
it; there is no second implementation to drift.

The evaluator applies the orders to a copy of the snapshot and reports:

* **blocking** findings — hard rules, including a paused account, a loss breach,
  insufficient cash, a stale price, a sell larger than the position, a broken
  board lot, or any configured limit being exceeded;
* **warning** findings — allowed, such as liquidity that cannot be evaluated
  because no volume history exists, or a pre-existing breach carried through a
  transition window;
* **info** findings — research-quality notes such as concentration or the
  projected account.

Every finding carries `pre_existing`, and the verdict carries
`account_compliant`: both are computed from the account *before* the orders, so a
reviewer can tell "this order breaks a rule" from "this rule was already broken,
and this order either improves it or makes it worse".

Missing information is never treated as zero. A symbol without volume history
produces a visible `liquidity_unevaluated` warning, and a symbol without a price
produces a blocking finding instead of a guessed value.

### Snapshots and the stale-approval rule

Every evaluation freezes the account it judged (`risk_snapshots`) and writes one
audit row (`risk_evaluations`) naming the door, the strategy, the signal, the
policy version, the snapshot, and the verdict. Orders reference the evaluation
that authorised them (`orders.risk_evaluation_id`).

`preview_id` is a hash of the orders, the snapshot and the policy version — and
deliberately not of the door or the clock. `/api/paper/rebalance/execute`
requires that id, recomputes the evaluation against the current account, and
refuses with `409` when the two differ, naming what changed (prices, cash, or the
policy version).

Recomputing before the write closes the "old approval" gap, but not the race: two
requests can both pass that comparison and then both write. So execution also
claims the approval *inside the writing transaction*:

1. `INSERT` the `(account_id, preview_id)` pair into `risk_preview_claims` with
   `ON CONFLICT DO NOTHING`;
2. compare the hash of the account state the approval was judged against with the
   state inside the transaction;
3. confirm the `(policy_id, version)` the approval was judged under is still the
   one activated for the account;
4. only then apply the fills.

If the claim already exists, the request is refused as an executed approval; if
the account moved, it is refused as a stale approval. Either way the transaction
rolls back, so the loser leaves no claim, no fill and no cash change behind. Two
concurrent executions of one approval therefore produce one set of fills, never
two.

The store applies orders in a single transaction with `BEGIN IMMEDIATE` and rolls
back on any error, so a refused check or a mid-flight failure cannot leave the
account half-modified.

## Holdings risk

`alphalab/analytics/holdings_risk.py` analyses the positions the account really
holds, from daily closes:

* **contributions** — each position's Euler share of portfolio volatility
  (the contributions sum to the portfolio volatility, the shares to 1.0);
* **concentration** — largest position, top-3 share, HHI, and effective number
  of positions;
* **historical scenarios** — the worst non-overlapping windows for these exact
  weights, replayed on the supplied history. A window is a run of consecutive
  **trading sessions**; if any session inside it lacks a return, the window is
  skipped instead of gluing the surrounding sessions together;
* **parameter shocks** — every price down 10%, volatility × 1.5, and every
  pairwise correlation shifted by +0.2;
* **tail risk** — historical Value-at-Risk at the configured confidence and the
  expected shortfall beyond it, reported as positive losses (a 95% VaR of 2.1%
  means the worst 5% of the supplied days lost at least 2.1%);
* **diversification** — the weighted average of the positions' volatilities, the
  diversification ratio against the portfolio volatility, and the average
  pairwise correlation;
* **liquidity** — per position, the trading days needed to exit it at a given
  share of its average daily volume (10% by default), the slowest position, and a
  `slow` flag against the configured limit. The estimate needs volume history, not
  price history, so it is reported even when the covariance inputs are too short;
  a symbol without volumes is `evaluated: false` with a reason;
* **hedge advice** — two tiers, both advisory: the exposure needed to bring the
  annualized volatility down to a target, and a minimum-variance beta hedge
  against a supplied benchmark (see below);
* **assumptions and gaps** — frequency, window, source, and an explicit
  `unevaluated` block for positions without enough history.

Every path returns the same shape. An account with no valued holdings, or one
whose history is too short, gets explicit `null` numbers with
`evaluated: false` and a reason — never `{}` and never a zero. That keeps the
response safe to render: the console shows "not evaluated" and the explanation
instead of a number it would have to invent.

The analysis is a pure function of frozen inputs (`frozen_inputs` →
`input_hash` → `analyse`). The service stores the inputs next to the result in
`risk_analyses`, keyed by that hash, so a repeated request replays the stored
result instead of recomputing a different number. Risk metrics describe past
co-movement of those holdings; they are not a forecast and not a guarantee.

### Hedge advice

Hedging here is advice, never an order: there is no broker, no future and no
option in this project.

**Tier 1 — exposure.** The analysis scales the invested exposure so the
annualized volatility falls to `target_annualized_volatility` (default 15%):
`exposure = min(1, target / volatility)`, and the cash weight is its complement.
The projected volatility and expected shortfall are the current numbers times that
exposure. The exposure is capped at 1.0: the advice never levers a paper account,
and a target above the current volatility says "no de-risking required".

**Tier 2 — beta hedge.** When a benchmark series is supplied, the analysis runs a
minimum-variance regression of the portfolio's daily returns on the benchmark's:
beta, correlation, `R²` (the hedge effectiveness), the notional to short
(`beta × covered value`) and the residual annualized volatility. The regression
uses the positions with evaluable history and their normalized weights, so the
notional covers only the **covered value**: `coverage` is the share of the
holdings the estimate applies to, `partial` flags incomplete coverage, and the
note names the share. When the portfolio or benchmark has no variance, or beta
or correlation is not finite, the block stays `evaluated: false` with `null`
numbers and a reason — never `NaN` and never a clipped `R²`. The notional is
advisory; negative beta is reported as a signed number rather than hidden.

The service can supply an **equal-weighted proxy of the bundled universe**
(`benchmark: "universe"`, the default; `"none"` disables it). The proxy is
labelled `kind: "proxy"` and never presented as an investable index: it exists to
show the calculation with the bundled data, and basis risk is part of the answer.

Three limits are part of the response, not a footnote: a hedge reduces expected
return and leaves basis risk; it removes market risk only, so a concentrated book
keeps its specific risk; and correlations rise in a crisis, exactly when the
hedge is needed. Without a benchmark, or with too little overlap, the beta block
is `evaluated: false` with a reason.

## API

| Method and path | Purpose |
| --- | --- |
| `POST /api/paper/orders` | Manual order; enforces the same blocking rules and returns `409` with the findings when refused |
| `POST /api/paper/rebalance/preview` | Builds and judges the proposal; returns checks, findings, policy, snapshot and evaluation ids |
| `POST /api/paper/rebalance/execute` | Requires `preview_id`; refuses a stale preview (`409`) and a blocked proposal (`409`) |
| `GET /api/paper/risk/policy` | The policy in force plus the full version history |
| `POST /api/paper/risk/policy` | Publishes the next version (reason required), activates it, and returns the impact on the current account |
| `POST /api/paper/risk/policy/preview` | Validates a proposed version and returns its impact; writes nothing |
| `POST /api/paper/risk/policy/compare` | Judges the current proposal under the active rulebook and the proposed one, and lists what would flip |
| `GET /api/paper/risk/compliance` | Point-in-time state of the account against its rulebook, including the transition window |
| `GET /api/paper/risk/evaluations` | The audit trail, newest first |
| `POST /api/paper/risk/analysis` | Holdings risk for the current account, replayed from frozen inputs; `benchmark: "universe" | "none"` controls the optional beta hedge |
| `POST /api/paper/risk/resume` | Clears a pause explicitly, recording why |

The Risk Console (`apps/desktop/src/widgets/execution/RiskConsole.tsx`) shows the
active rulebook, the account's compliance with it (breached limits and any active
transition window), separates blocking checks from warnings and research notes,
and exposes the holdings analysis, including tail risk and diversification.

### Where it lives in the workbench

The console is the `trading.alerts` widget. Open the **Validation** mode and use
the **+** button in the toolbar; the widget is listed there. It was previously an
active widget that no workspace mode offered, so the add-widget menu could never
reach it; `apps/desktop/tests/workspaceModes.test.ts` now fails if a mode offers
an unknown widget or if the console leaves every mode.

For a quick look without the interface, the backend serves the same data. Run
`python -m uvicorn apps.api.main:app --port 8000`, then open `/docs` for an
interactive reference; the frontend development server is
`npm --prefix apps/desktop run dev:web`, which proxies `/api` to that port. The
one-command check of the acceptance criteria — including the transition window,
the dry run and the compliance snapshot — is `python scripts/check_paper_risk.py`
(21 verdicts, no test framework needed).

## Tests

| File | Covers |
| --- | --- |
| `tests/execution/test_risk_policy.py` | Validation, versioning, immutability, activation precedence |
| `tests/execution/test_risk_guard.py` | Thresholds, cash, non-finite values, missing prices, existing positions, pause and resume, fingerprints, severity |
| `tests/execution/test_price_freshness.py` | The optional price-age rule: fresh, stale, boundary, disabled, unknown dates, validation |
| `tests/execution/test_risk_transition.py` | Pre-existing breaches, transition window, expiry, per-symbol concentration, flow limits staying hard, publish impact |
| `tests/execution/test_holdings_risk.py` | Contributions, concentration, scenarios (including missing-session gaps), shocks, tail risk, diversification, liquidity, hedge advice (coverage and zero-variance guards), unevaluated gaps, reproducibility |
| `tests/execution/test_risk_audit_pruning.py` | Dry-run counts, protected evaluations, orphan snapshots, the `--apply` path |
| `tests/execution/test_paper_risk_service.py` | The five acceptance criteria end to end at the service layer |
| `tests/api/test_paper_risk_api.py` | The same guarantees through HTTP, including a direct call that bypasses the UI |

Run them with `python -m pytest tests/execution tests/api/test_paper_risk_api.py -q`.

## Boundaries

The layer governs research and paper accounts only. It does not connect a broker,
submit a live order, or give an Agent trading authority, and it keeps the existing
single SDK/event-based backtesting path rather than introducing a second one.
Backtest results that were already frozen are never rewritten when a policy
changes: they record the rulebook they ran under.
