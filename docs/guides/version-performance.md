# Comparing two saved strategy runs

In the validation workbench, open Strategy Compare and select two saved runs.
Check their IDs, dates and strategy revisions. Use Swap to reverse the comparison.
Selecting three to six runs keeps the original multi-run view. In Report Compare,
open Performance and choose a verified backtest from each report. The comparison
reads stored returns only. It never reruns historical code.

## Reading the table

- Delta is target minus baseline. Returns, volatility and drawdown changes are
  percentage points. Sharpe and Calmar changes are differences of ratios.
- NAV starts at 1. Drawdown equals NAV divided by the highest NAV so far,
  including the initial 1, minus 1. Maximum drawdown is the minimum of this
  series. A positive change indicates a shallower worst loss.
- Annual return, annual volatility and Sharpe use stored metrics. Zero
  volatility leaves Sharpe undefined. Calmar divides annual return by the
  absolute worst drawdown and is undefined without a loss from peak.
- Missing or differing project, strategy, dates, profile, snapshot, settings,
  execution metadata or validation hash suppress deltas. Matching metadata
  alone cannot establish that a particular edit caused a change in performance.
- Report export preserves the original report order. Swap only changes the display.

## Reproduce

Run `python -m scripts.demo_issue17_finance CASE_DIR` with a new empty directory.
Start the workbench with ALPHALAB_RUNTIME_DIR pointing to CASE_DIR/runtime and
ALPHALAB_APP_DATA_DIR pointing to CASE_DIR/seed. Select Momentum comparison.
Use the first two run IDs listed in case.json (20 and 60 sessions), then compare
the first and third runs to check the restored version. The changed live control
should suppress deltas. This fixture uses synthetic prices.
