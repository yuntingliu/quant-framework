# Reproduce a versioned momentum report

The case exercises the strategy repository, snapshot-backed backtest service, validation bundle, report history and local Conexus Host. The integration uses the snapshot implementation from PR #45 at `ee88606` and experiment records from PR #63 at `7d58a2d` with the report implementation from PR #57 at `8b8713c`. The query benchmark loads the earlier reference validator from Git commit `332d61f`; keep that commit available in the checkout.

From the repository root, use Python 3.12 and Node 22.18 or newer. The local deployment guide covers building the workstation. A fresh checkout needs the Python application dependencies and the Host runtime.

```bash
python -m pip install -e '.[app,dev]'
python scripts/build_conexus_runtime.py
npm --prefix apps/desktop ci
NODE_OPTIONS=--max-old-space-size=6144 npm --prefix apps/desktop run build:web
case_dir=$(mktemp -d)
PYTHONPATH=. python scripts/demo_issue17_finance.py "$case_dir"
PYTHONPATH=. python scripts/demo_issue17_publication.py "$case_dir"
```

The first command that uses the case directory requires an empty directory. It writes the isolated runtime and a `case.json` containing every dated return, the three frozen runs, their references, the changed-market control and the timing results. Run IDs, manifest capture times and timings vary by execution.

## Financial question

If the momentum lookback changes, can a reader reproduce the original result and identify the code and market data behind each report?

The case generates three synthetic equity price series on weekdays. It ranks the securities at month-end, selects one, caps its target weight at 10% and applies the stock template's next-session-open execution, commission rate of 0.025% and slippage rate of 0.02%. The series include pre-sample warm-up. The evaluation covers 2 January through 28 June 2024. The synthetic calendar, prices, depth and flat cash return are assumptions for this reproducibility exercise.

The first run uses a 20-session lookback. The second changes the versioned factor to 60 sessions. The third restores the original factor through the preview and restore APIs. It creates a new factor history entry and reuses the immutable strategy bundle with identical source. The driver requires all daily returns of the restored run to equal the original, requires the 60-day series to differ, and independently compounds the returned daily values against the stored total. A fourth run uses the deliberately changed live prices and must differ from the snapshot replay.

## Correctness and performance checks

The benchmark asks the earlier and current validators to check identical references against the same database. It exercises a correct report and a report with one wrong strategy revision. It records the overall status and the individual backtest status for each. Timings measure 30 warm queries after a warm-up call, in milliseconds per validation. They exclude network, rendering and backtest execution.

The second script starts the production local Host and HTTP API. A deterministic model issues the standard create, project-tool prepare, edit and complete calls. Real financial results supply the report values. A successful edit publishes the draft and all three workspace outputs together. A negative control attempts the unsupported legacy Document write and verifies that the draft stays outside published report history, prior outputs keep their run IDs and none of its references is confirmed. An unchanged draft can be retried. After restarting both processes, the script checks two distinct report IDs, their exact Markdown, four pinned references each, strategy revisions and cumulative returns.

## Show the results

```bash
ALPHALAB_RUNTIME_DIR="$case_dir/runtime" ALPHALAB_APP_DATA_DIR="$case_dir/seed" python -m alphalab.cli dev serve --agent local
```

Select **Momentum comparison**, open **Report**, select either momentum report and open **Evidence**. Compare the observed return, sample, strategy version and snapshot, then open the linked backtest. The two reports remain separately selectable after restart.

## Include an experiment and its held-out trial

On a fresh finance demo directory, pass `--experiment` to the publication step.
The experiment uses the same frozen bars to validate the 20- and 60-session
candidates in January–March 2024 and tests the selected candidate in April–June.
The Agent reads the recorded IDs through its production tools, and publishes a
third report. After restart the script checks the experiment, held-out trial,
exact backtest and return. It writes their IDs to `experiment-evidence.json`.

```bash
PYTHONPATH=. python scripts/demo_issue17_publication.py --experiment "$case_dir"
python -m pip install playwright
python -m playwright install chromium
PYTHONPATH=. python scripts/check_issue17_integrated_ui.py "$case_dir"
```

The browser check changes a validation parameter in this disposable case,
restores it in the workbench, reloads the page and replays the original full
sample. It compares every daily return. It opens both report links from another
project, checks the held-out result and counts jobs before and after navigation.
Screenshots and the resulting IDs are saved under `browser/`.
