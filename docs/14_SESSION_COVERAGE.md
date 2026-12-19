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
  has a hard ceiling of 5 million keys. More than 100 distinct ranges in one category
  produce a summary for that category with no bulk remedy. Narrow the project scope
  before retrying. A scope containing more datasets can require a larger row budget.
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
Only consistent boolean flags count as evidence. Numbers and strings require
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
be finite. The adjustment check excludes invalid ratios from jump samples.
Older plans also require live evidence before any bar request can run.
A stale plan or failed verification stops the remaining steps.
The benchmark restores synthetic bars directly in a temporary store.
It never submits a real sync job.
