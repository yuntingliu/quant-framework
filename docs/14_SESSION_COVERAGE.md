# Trading-session coverage for Research Readiness

Issue #14 · Rule `coverage.sessions`

A catalog range can span a missing day. Joining required fields to the observed bars
also loses the missing day when each dataset drops the same keys. This rule generates
candidate security-days independently before checking for matching observations.
It runs only inside a requested readiness evaluation and uses no network calls.

## Input and limits

Install the project with `python -m pip install -e ".[dev,app]"`. The default
dependencies include `exchange-calendars`. Existing API, CLI and Python callers keep
their research scopes. Run `python -m pytest -q tests/dataio/test_session_coverage.py`
for a local reproduction with temporary Parquet partitions.

- Use the packaged XSHG session labels for six-digit `.SH` codes. Treat XSHG as a shared-session
  proxy for `.SZ`. A venue-specific closure in Shenzhen needs independent confirmation.
  Unsupported venues and calendar years receive an unevaluated finding. No weekday
  fallback or live provider lookup is used. This rule uses 1999 as a conservative
  lower bound and stops at the installed calendar's upper bound.
- Inspect dates from the requested start through the earlier of the end and the decision
  date. The latest unambiguous instrument record for each symbol available at that
  decision date can narrow the candidate interval. A recorded UTC retrieval time
  must also fall on or before the decision day in Shanghai. Older records without
  retrieval timestamps rely on the snapshot date. A later snapshot cannot excuse
  a gap. Without a boundary the symbol stays in scope. Contradictory or malformed
  boundaries require review and cannot authorize a request.
- Expect a bar from the listing session up to the session before delisting, in
  line with the SDK and daily quality checks. Keep an existing delisting-day
  observation as a terminal record. Never request a missing bar on that date.
- The rule checks daily bar keys for a fixed research universe. It does not reconstruct
  changing index membership or establish the validity of every price or factor value.
  Separate rules continue to check fields, keys, schema and execution state.
- The partition catalog and the daily audit use the same Shanghai date labels.
  Compact YYYYMMDD integers are calendar dates. Timestamps with a timezone are
  converted to Shanghai before taking the date. A malformed date in a scanned
  bar, suspension or instrument batch prevents a confirmed session repair.
  Two bars at different times on the same local day are duplicate daily keys.
- Count the candidate grid against the shared row budget before allocation. The grid
  has a hard ceiling of 5 million keys. A scope containing more datasets can
  require a larger row budget.
  The budget counts rows after scope filtering plus grid cells. It does not cap
  file metadata reads, catalog indexing, physical bytes or process memory.

## Interpretation

| Observation during a session | Finding | Bar repair |
| --- | --- | --- |
| Bar present in the listing interval | No missing bar | None |
| No bar and trading confirmed by a false suspension flag | Blocked | Exact symbol and date span |
| No bar and confirmed suspension | Counted separately | None |
| No bar and absent, null, conflicting or invalid suspension evidence | Not evaluated | Verify state first |
| Observed session bar outside the known listing interval | Blocked | Inspect instrument evidence |

A missing flag beside a present bar is handled by `execution.partial_state`.
Only consistent boolean flags count as evidence. If a retrieval timestamp
is supplied for a status or instrument, it must be available by the end of
the decision day in Shanghai. Naive timestamps are treated as UTC. Historical
rows without a retrieval timestamp retain their previous behavior. Numbers and strings require
review. Confirmed suspensions permit a whole range without observed bars.
A report with only unevaluated gaps is `partial` and has `complete=false`.
A mixed report can be blocked and incomplete simultaneously. Confirmed suspensions
are exempt from the missing-bar rule. This does not assert that a filled bar is executable.

Read the overall counts once from `data_version.session_coverage`. The counts for
candidate keys equal observations in the interval plus confirmed gaps, unknown gaps
and suspensions without bars. Calendar version, session digest, bounds and the
partition metadata of instruments and suspension states support reproducibility.
The calendar package is a historical reference and does not archive publication
vintages of exchange announcements.

## Adaptive evidence and repair batches

Up to 100 distinct intervals per category retain their individual findings.
Above that limit the scanner partitions the run index by the first session
of each interval, in windows of 64 exchange sessions. The full row determines
the end of a run, including across holidays or years. Each run belongs to one
window. The two categories use independent indexes over the same in-memory
grid. There is no recursion or repeated partition read.

The summary finding still has `truncated=true` for older readers of the inline
list. New readers use its `category` and `ranges` (inclusive dates and symbols).
Only `missing_keys` with confirmed trading can generate bar jobs.
`data_version.session_coverage` gives `segmented`, `windows` (maximum occupied
start windows in either category, one on the fast path) and `scan_complete`.
This describes supported calendar coverage, independent of the report's
overall `complete` flag. The limit per category is 10,000 different ranges
and 150,000 symbol/run pairs. On overflow the *whole* affected category is
listed under `incomplete`, its counts are retained and no partial list is
submitted. Narrow the original scope, keeping the decision cutoff in mind.
The other category remains usable. Memory for the grid is linear in the
candidate key count. Range extraction scans each mask once and sorts the
distinct intervals within windows.

Inspect all targets with `plan_repair(report).iter_steps()`. Each bar request
has at most 1,000 symbols. Up to 100 steps use the original `plan.steps`.
For larger plans `steps` is empty and `batches` holds the exact ordered
requests. Select exactly one batch via `plan.for_batch(i)` before calling
`execute_repair`. An unselected or oversized plan stops without submitting.
The repair API requires `confirm_repair=true` and a zero-based `batch_index`
for these plans (otherwise HTTP 422 after confirmation). The CLI equivalent
is `--confirm --batch-index 0`. Refresh the report and review the new batch numbering
after each batch. A running repair excludes overlapping submissions
to the same operations store (HTTP 409). Stop on any failure and refresh the report. A verified
batch can leave outstanding gaps elsewhere in the scope. Refresh legacy
truncated reports to obtain the additional evidence.

## Repair verification

Equal missing intervals are grouped across symbols. A run ends when a required session
is present or its evidence changes. Existing repair confirmation and failure-stop
semantics apply. Only confirmed session gaps produce automatic bar requests.
Field and schema defects remain visible for manual investigation. Each submission
requires a fresh check that the exact planned keys still lack prices and have
reliable evidence of trading. Verification checks overlapping dates and symbols so a separate
open interval for the same symbol cannot cause a false failure. Rechecking must
still evaluate the rule. Each repaired key needs a unique stored bar, finite
positive adjusted and raw closes, a reliable false suspension flag and usable
values for the explicitly requested bar fields. Required numeric values must
be finite, requested prices positive and volume and amount nonnegative.
Default checks inspect observed OHLC values and activity even without
explicit field requirements. A repair also checks available OHLC
columns and both closing prices before accepting a write. The adjustment check excludes invalid ratios from jump samples.
Older plans also require live evidence before any bar request can run.
A stale plan or failed verification stops the remaining steps.
The benchmark restores synthetic bars directly in a temporary store.
It never submits a real sync job.

## Scope integrity and execution evidence

Filter by canonical security before validating market dates. Ambiguous ownership
or a bad in-scope date leaves coverage unevaluated. Missing raw range columns
on legacy rows are allowed when all three are absent and the contract only
needs raw close. A partial raw range, impossible OHLC ordering, nonfinite or
nonpositive prices and negative activity are invalid. No activity is distinct
from a missing bar. A suspended placeholder can be valid price history.
An open flag with zero volume or turnover warrants review. It does not prove
an executable market, a halt or a missing quote. This can occur near listing
or delisting boundaries. Avoid inferring the reason from the price alone.

Set `require_trading=true` in the scope or use `--require-trading` for a
conservative activity check. A suspended or zero-activity session then prevents
complete execution evidence. Positive turnover does not guarantee a fill.
Missing state remains unevaluated. Bad values never create a download remedy.

## Publication boundaries

A targeted bar job carries the decision date, fields and row budget. Check both
price legs for equal, unique keys and restrict each response to its request.
Validate the union against the exact authorized symbols and market sessions,
then run quality checks in temporary storage. Under the dataset locks recheck
live evidence before inserting only missing keys. Stage affected partitions,
preserve other rows, replace each file atomically and verify the published keys
before checkpointing. Catchable publication failures restore affected files.
A hard process exit can leave verified partitions, stale metadata and temporary
files. Inspect the store and regenerate the plan. Earlier successful steps
remain committed. There is no multi-file crash transaction. Ordinary sync
retains incremental chunk publication and may refresh existing requested rows.
Use the built-in executor for these guarantees. Arbitrary callbacks that write
directly to files or launch unrelated writers are outside this protocol.
