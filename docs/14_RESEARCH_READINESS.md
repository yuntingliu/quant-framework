# Research Data Readiness

The runtime catalog answers "does this dataset have files and rows". Readiness
answers the research question: for an explicit universe, date range, field set,
and decision date, is the stored data usable, and if not, which exact gaps must
be repaired before a result can be treated as evidence.

This document covers the contract, the rule set, the report format, repair
execution, and the remaining limits. The implementation is
`alphalab/dataio/readiness.py` and `alphalab/dataio/repair.py`.

## Research contract

A `ResearchScope` is the only input. It is persisted with every report and
hashed into the report digest.

| Field | Meaning |
| --- | --- |
| `project_id` | Owning research project. Reports are listed per project. |
| `symbols` | Explicit universe. Index membership is not expanded in this iteration. |
| `start`, `end` | Requested research sample bounds. |
| `as_of` | Decision date used by point-in-time audits; defaults to `end`. |
| `fields` | Dataset id to required field names, for example `{"rq.daily_factors": ["market_cap"]}`. |
| `indexes` | Optional index ids whose constituent snapshots are audited. |
| `max_rows` | Scan budget for one evaluation. |

`scope.datasets` includes each declared dataset plus `rq.bars`. Daily bar coverage
uses an independent [exchange calendar](14_SESSION_COVERAGE.md) with suspension
and instrument evidence. The calendar check also runs without a field list.

The contract is intentionally explicit. A project's `DATA_REQUIREMENTS` already
lists factor inputs; the caller maps those to dataset fields. A readiness check
without declared fields still checks session coverage and the state of observed bars.

## Statuses

| Status | Meaning |
| --- | --- |
| `ready` | Every applicable rule was evaluated and produced no finding. |
| `warning` | Something worth knowing, but the data is usable. |
| `partial` | No blocker, but at least one condition could not be evaluated. |
| `blocked` | At least one confirmed defect makes the scope unusable as evidence. |

`complete` is separate from `status`: it is `false` whenever any finding is
`not_evaluated`. A report lists both `evaluated_rules` and `unevaluated_rules`
with a reason so "not checked" can never be read as "passed".

Finding levels are `blocked`, `warning`, and `not_evaluated`. Rules that do not
apply to a scope (for example constituent audits without `indexes`) are omitted
from `evaluated_rules` instead of reporting a pass.

## Rule set

| Rule | Checks | Default level |
| --- | --- | --- |
| `coverage.fields` | Required field coverage over scoped bar keys, canonical rows, and symbol coverage | `blocked` at zero, `warning` below complete |
| `coverage.dates` | Catalog health and non-bar date bounds through the decision date | `blocked` |
| `coverage.sessions` | Expected security-days, listing boundaries and suspension evidence for mainland daily bars | `blocked` for confirmed defects, `not_evaluated` for uncertainty |
| `keys.duplicates` | Duplicate primary keys inside the scope | `blocked` |
| `schema.partitions` | Partition columns against the dataset contract; emits a schema fingerprint | `blocked` when a key column is missing, otherwise `warning` |
| `pit.available_date` | Canonical `available_date` against the later first disclosure of both statements | `blocked` when availability precedes disclosure, `warning` after 31 days |
| `pit.first_disclosure` | Canonical row built from the earliest original vintage rather than a revision | `blocked` |
| `pit.revision_present` | Revised statement rows exist for the scope | `warning` |
| `pit.late_disclosure` | Original disclosure after the reporting deadline (30/62/31/120 days by quarter) | `warning` |
| `universe.future_constituent` | Only future constituent snapshots exist, or the used snapshot is old | `blocked` / `warning` |
| `prices.adjustment` | Adjusted and raw prices yield a positive, finite ratio; large ratio jumps are reported | `blocked` for invalid ratios, otherwise `warning` |
| `execution.partial_state` | Suspension state covers the scoped bar keys | `not_evaluated` when incomplete |

Point-in-time rules only read statement rows disclosed on or before `as_of`. A
revision found later is reported as an existing revision, never used to
reinterpret an earlier decision.

## Report

A report contains the scope, `rule_version`, `checked_at`, `data_version`
(per-dataset partition counts and a metadata digest), `counts`, findings, and the
evaluated/unevaluated rule lists.

```json
{
  "report_id": "8b0f...",
  "status": "blocked",
  "complete": true,
  "rule_version": "readiness-v1:...",
  "scope": {"project_id": "example", "symbols": ["000001.SZ"], "start": "2023-01-01", "end": "2024-04-21", "as_of": "2024-04-21"},
  "data_version": {"aggregate": "3f2c...", "datasets": {"rq.bars": {"files": 17, "digest": "..."}}},
  "findings": [
    {"rule": "coverage.fields", "level": "blocked", "message": "Daily factor 'roe' is absent from the stored data",
     "evidence": {"dataset": "rq.daily_factors", "field": "roe", "covered": 0, "expected": 330},
     "remedy": {"dataset": "daily-factors", "datasets": ["daily-factors"], "symbols": ["000001.SZ"], "start": "2023-01-01", "end": "2024-04-21", "fields": ["roe"]}}
  ]
}
```

Evidence is part of the contract. A finding must name the dataset, the field or
partition, and a count or sample so it can be rechecked without rerunning the
whole rule.

## Repair

`plan_repair(report)` groups repairable findings by `(dataset, start, end)`,
merges symbols and fields, and clamps every request to the original scope.
Out-of-scope symbols are dropped with a warning. Findings without a remedy, and
`not_evaluated` conditions, are listed as skipped. Plans cover `blocked`
findings by default; `include_warnings=True` also plans `warning` findings.
Warnings describe usable data, and a warning that survives a resync would
otherwise stop the plan before later blockers. Blocked steps always run first.

`execute_repair(plan)` submits one `SyncRequest` per step with `force=true`,
waits for the terminal status, and then re-runs the same scope. A step is
`resolved` only when the corresponding findings are gone from the new report.
The rules are:

- Only the gap is requested: dataset, symbols, dates, and fields come from the
  remedy, never from the whole store.
- A successful job is not evidence. The report after repair is.
- The first failure stops the plan and marks the remaining steps `skipped`.
- Repair never deletes rows and never removes a symbol to make a report pass.
- A job that is still running when the wait times out is reported as `timeout`
  with its job id, not as a failure; the data was never verified.
- The API and CLI hold a shared local process lock (`repair-run`) for a
  complete repair. A second lock (`sync-job-queue`) protects job admission and
  execution through the last write, including work that outlives a caller timeout.
  A waiting client cannot clear either lock. OS process exit releases ownership.

Repair runs and per-step outcomes are stored in `repair_runs`. Recovery may mark
an abandoned coordinator interrupted only after acquiring its lock. A crashed
repair requires another explicit decision. Never blindly replay a legacy forced
range update whose purpose cannot be established. Health and history reads do
not resume work. This protocol assumes cooperating processes on one local
filesystem and cannot fence older binaries or writers bypassing RuntimeStore.
Issue #13 owns general scheduling, resumability and provider rate limiting.

The readiness POST includes `repair_preview` with step and exact bar-key counts,
datasets, security counts and date bounds. Large plans require exactly one
zero-based `batch_index` and explicit confirmation. Pass the preview's
`plan_digest` to bind confirmation to a new live check of the stored report.
HTTP 409 signals competing work or a stale confirmation. HTTP 422 signals an
invalid selection or request. Refresh the report after each batch. In the CLI
use `--confirm --batch-index 0` for the first batch. A timeout is unverified
and exits nonzero. Small plans omit the index.

Index-component repairs require explicit index symbols. Daily-factor requests
preserve the declared factors. All requests end by the decision date. The
1,000-symbol step limit applies to daily bars. Other sync types retain their
own provider chunking and dataset-specific scopes. A financial statement
refresh uses the paired income and balance inputs for canonical derivation.

## Bounds

- Every read is projected to the columns a rule needs and filtered to the scope.
- Catalog date pruning retains partitions with undecidable market dates for scoped inspection.
- `max_rows` bounds the work; exceeding it turns the rule into `not_evaluated`
  with the scanned row count.
- For an incomplete market schema, the symbol projection distinguishes unrelated partitions.
- `data_version` hashes file metadata, not file contents.
- `/api/health` is unchanged and never evaluates readiness.

## Interfaces

CLI:

```text
alphalab data readiness --project example --symbols 000001.SZ,600000.SH \
  --start 2023-01-01 --end 2024-04-21 \
  --field rq.daily_factors:market_cap,roe \
  --field canonical.fundamentals:roe
alphalab data repair <report_id> --confirm
```

HTTP, below `/api/data-sync`:

| Method and path | Purpose |
| --- | --- |
| `POST /readiness` | Evaluate and persist one scope. |
| `GET /readiness?project_id=` | List stored reports, newest first. |
| `GET /readiness/{report_id}` | Read one stored report. |
| `POST /readiness/{report_id}/repair?confirm_repair=true` | Plan and start a repair in the background. |
| `GET /repairs/{repair_id}` | Read repair status, steps, and the resulting report. |

The Agent tool `data.readiness` exposes the same evaluation without persisting a
report.

## Limits

- Constituent snapshots are month-end. Intra-month membership cannot be judged,
  so the audit reports snapshot age rather than daily accuracy.
- No corporate-action dataset exists. Adjustment audits can detect impossible
  ratios and unexplained jumps, but cannot confirm the corporate action.
- The fixed universe uses XSHG as a proxy for Shenzhen. Session gaps without
  reliable trading evidence require investigation before any automatic bar repair.
- Canonical fundamentals do not retain `info_date` or `if_adjusted`; point-in-time
  rules join statement staging. If staging is missing, the rule reports
  `not_evaluated` rather than assuming the canonical row is correct.
- Repair scheduling reuses the existing single-worker sync manager. The unified
  plan, queue, and concurrency work in issue #13 is not a prerequisite for
  planning, but complete scheduling semantics depend on it.
- The Data Workbench now shows a readiness panel: it runs only on an explicit
  click, requires an explicit symbol list, and shows the status, counts,
  findings, and repair progress. The API, CLI, and tool surfaces remain the
  primary interfaces for automation.
- Readiness judges data availability, not strategy outcomes. A repaired but
  still empty result (zero trades or a flat return) remains a research finding
  to investigate; it is never treated as proof that the data is complete.

## Verification

- `tests/dataio/test_session_*.py` covers missing security-days, snapshot and
  budget boundaries, ambiguous trading evidence and stale repair plans.

- `tests/dataio/test_research_readiness.py` seeds missing fields, late
  disclosure, revisions, future constituents, old partitions, duplicate keys,
  budget exhaustion, scope isolation, deterministic reports, a malformed
  partition, an adjustment jump, and the reporting lag of quarterly data.
- `tests/dataio/test_gap_repair.py` covers plan minimality, scope clamping,
  warning opt-in, verification of a successful job, stop-on-failure, timeouts,
  refused concurrent syncs, and interrupted runs.
- `tests/api/test_readiness_api.py` covers persistence, history, confirmation,
  background repair, and explicit errors.

## Real-data check

A partial RiceQuant sync (six symbols, 2023-01-01 to 2024-06-30; bars, market
state, daily factors and index membership for all six, statements for five)
produced the intended end-to-end sequence:

```text
BEFORE  blocked  counts={blocked:1, warning:4, not_evaluated:0}
        blocked: no canonical fundamentals for 601318.SH
        warnings: 20 revised statement rows, 4 late disclosures,
                  one >20% adjustment-ratio jump, warm-up roe coverage
PLAN    fundamentals  601318.SH  2023-01-01..2024-06-30
REPAIR  succeeded   step resolved=true (verified against stored data)
AFTER   warning  counts={blocked:0, warning:4, not_evaluated:0}
```

That run found two defects the synthetic fixtures had not reached, both fixed
with regression tests:

- The adjustment-jump evidence read a `__date` column through `itertuples`,
  where pandas renames leading-underscore fields, so any real dividend or split
  crashed the rule.
- Date coverage applied the 7-day daily tolerance to canonical fundamentals,
  whose stored range legitimately lags a research window by the annual reporting
  deadline. A correct quarterly dataset was reported as blocked, and a repair
  that had actually succeeded was then judged failed. Quarterly datasets now use
  the 121-day reporting lag.

The remaining warnings are real data properties, not defects: the vendor keeps
statement revisions, some disclosures arrive after their reporting deadline, a
dividend changes the adjusted/raw ratio, and the first synced quarters lack the
prior-year history that `roe` needs.
