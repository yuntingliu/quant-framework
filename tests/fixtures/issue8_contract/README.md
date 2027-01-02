# Issue #8 trial-record fixtures

These files pin the Issue #8 neutral trial-record contract consumed by the
Issue #9 evaluator.

- `trial_record_5683d27.json` and `trial_record_7d7d67a.json` are historical
  snapshots of `TrialRecord.to_dict()` from Issue #8 PR #39. Their stub task
  identifiers and category names predate the Issue #7 task vocabulary, so they
  are retained for `--shape-only` compatibility checks and are not expected to
  pass strict suite-identity validation.
- `trial_record_aligned.json` is a normalized example of the shared Issue #7 /
  Issue #8 / Issue #9 vocabulary: it uses an Issue #7 task identifier and
  `data_diagnostics` category, the canonical `not_run_budget` execution status,
  and the top-level `bookkeeping_only` execution mode. It must pass strict
  compatibility validation.
