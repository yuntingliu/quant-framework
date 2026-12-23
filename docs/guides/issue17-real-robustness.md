# Issue 17 • Historical A-share robustness and restoration checks

This offline exercise uses the repository's 300-stock QMT history, not synthetic
bars. The SDK calls this data profile `demo` because it uses the bundled files.
Prices are corporate-action adjusted. Verify the original data manifest before
interpreting anything. No RQ login or external feed is used.

## Reproduce from the repository root

Use the installed AlphaLab environment and a new output directory outside Git.
Keep the same directory across the four commands. On Windows PowerShell:

```powershell
$py = ".\.venv\Scripts\python.exe"
$out = "..\Ashare17-new"
& $py -X utf8 -m scripts.issue17_real_replay "$out\replay"
& $py -X utf8 -m scripts.issue17_grid "$out\grid" --workers 4
& $py -X utf8 -m scripts.issue17_audit $out
& $py -X utf8 -m scripts.issue17_results $out
& $py -m pytest -q tests/test_issue17_robustness.py
```

The replay creates an isolated application store. The grid uses one temporary
store per worker and retains daily returns, warnings, hashes and engine metrics
for each specification. The grid can resume an interrupted run with unchanged
scripts and engine. Always start a new output folder after SDK or data changes.
The grid run IDs identify archived JSON files, not permanent workbench entries.

To inspect the three saved restoration runs in a separate PowerShell session:

```powershell
$out = "..\Ashare17-new"
$env:ALPHALAB_RUNTIME_DIR = (Resolve-Path "$out\replay\runtime").Path
$env:ALPHALAB_APP_DATA_DIR = "$out\replay\seed"
.\.venv\Scripts\python.exe -m alphalab.cli dev serve --port 8019 --agent off
```

Open http://127.0.0.1:8019/app/ and choose A-share momentum 20 vs 60.
Open Validation → Strategy Compare. Match IDs to replay/verified.json. The
first and third runs should agree at every date. No historical package is
modified by the comparison. Regenerated IDs may differ.

## Design

- The monthly candidate set and split follow scripts/compare_course_strategies.py.
  Train on 2022-02-07 to 2023-12-29. Report 2024-01-02 to 2026-07-10 as
  previously inspected evaluation data. No new out-of-sample claim is made.
- The cost grid is 4 rules × 2 rebalance schedules × 4 fees × 4 slippage rates.
  Each scenario executes in the AlphaLab engine. The two cost knobs enter the
  same linear cost term. Equal combined rates must agree.
- Eight training baselines, sixteen further momentum settings and two medium-term
  comparison runs bring the total to 154. Results count the three replay runs
  separately. The window column uses 0 for the equal-weight control and 126
  for the intermediate signal that skips the most recent 21 sessions.
- The signal audit recomputes ranks from the close matrix and checks target
  names, weights, next-session dates and fixed costs. Target weights can
  differ from fills. This is not an independent audit of price availability.
- Paired circular block bootstrap intervals use seed 1701 and 5,000 draws.
  Each draw resamples contiguous differences with wraparound, then truncates
  to the original sample length. Intervals apply to 252 times the arithmetic
  mean daily spread, not compounded performance. These exploratory intervals
  do not adjust for searching over parameters.

## Read the artifacts

Ashare17.html embeds all plot data. results.csv indexes scenario outputs.
baseline.csv includes baseline costs across windows and sample periods.
daily.csv contains evaluation returns at baseline costs. calendar.csv
includes partial 2026. bootstrap.csv contains paired interval estimates.
signal_audit.csv covers each replay rebalance. All rates are decimal unless
marked as basis points. The raw flag fields must not be discarded.

The static liquid universe is selected using pre-sample activity and exclusion
filters. Its construction can introduce availability and survivorship bias.
Historical suspensions and price limits are incomplete, and there is no separate
stamp tax. The study cannot establish implementability or future profitability.
