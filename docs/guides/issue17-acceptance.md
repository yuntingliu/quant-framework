# Issue 17 acceptance guide

Use an isolated workspace and a fresh output directory outside the checkout.
Install the project development dependencies, Python Playwright and its Chromium
browser. For a local browser, append `--chromium <executable>` to the UI commands.
Run from the repository root with the project environment active.

```sh
python -m pytest tests -q
cd apps/desktop
npm ci
npm test
npm run lint
npm run build
npm audit --omit=dev
npm audit
cd ../..
python -m scripts.check_source_history_ui --python "$(python -c 'import sys; print(sys.executable)')"
python -m scripts.check_report_workbench_ui --python "$(python -c 'import sys; print(sys.executable)')"
python -m scripts.demo_issue17_finance ../issue17-check
python -m scripts.demo_issue17_publication ../issue17-check --experiment
python -m scripts.check_issue17_integrated_ui ../issue17-check
python -m scripts.check_issue17_performance ../issue17-check
```

Keep the same output directory for the last four commands. The publication
exercise uses a scripted model response. It checks persistence and rejection
paths without evaluating any model's ability to write strategies.

| Requirement | Evidence to inspect |
| --- | --- |
| Trace a report back to the exact code and validation inputs | Follow both bundle links after restart. Check manifest entries and saved results against the original run. |
| Preserve shared dependencies | Inspect the impact list before restoring a factor. Check that a failing probe leaves existing references intact. |
| Prevent data loss | Exercise name collisions, stale editors and unsaved buffers. Check old project, report and version references in migration tests. |
| Separate inspection from execution | Navigation and comparison must create zero jobs. Explicit replay must create one. |
| Compare equivalent runs | Check the signed difference against saved series, reverse the order, inspect drawdown and verify restoration. Suppress differences for unmatched controls. |
| Bound financial claims | Follow the [A-share protocol](issue17-real-robustness.md). Inspect costs, sample windows, the equal-weight control and execution limitations independently of replay equality. |

For focused debugging run `python -m pytest tests/api/test_source_history*.py tests/api/test_issue17_acceptance.py tests/integration/test_issue17_demo.py tests/test_issue17_robustness.py -q` in a shell with wildcard expansion.
Keep runtime files, screenshots, audit logs and completed acceptance records outside Git.
