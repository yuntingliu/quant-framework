# Report evidence and deterministic Issue #17 demo

The Report workbench links Conexus Documents to fixed research evidence without
copying report bodies into SQLite. Open **Evidence** to validate references, **Compare**
to inspect two reports, and **Export evidence** to download the Document and a fresh
server-validation snapshot.

## References

`workspaceResult` may declare `projectId` and these reference kinds:

- `strategy_package` and `validation_package`, with `revision`;
- `factor_evidence`, with an evidence `id`;
- `recipe_revision`, with `revision`;
- `backtest`, with a run `id`;
- `data_manifest`, with the manifest ID recorded by a linked frozen backtest;
- `experiment`, with the ID returned by the experiment API, and `trial`, with the trial row's own ID.

The server checks project ownership and the exact stored records. A trial carries
its parent experiment, candidate, stage, sample, execution status and any saved
project-owned result. A planned trial can be a verified record with no return.
A cited trial outside the cited experiments is a mismatch. A missing result or
an ID from another project is missing. An omitted experiment or trial ID is
unlinked. A workspace awaiting the experiment schema reports the link as
unavailable. Backtests also show a mismatch when the cited code revisions
disagree with their frozen inputs. An empty reference list is incomplete.

A manifest link verifies the hash of the manifest recorded by the linked run.
Historical replay additionally reads the separately retained snapshot objects
and frozen strategy, validation and recipe inputs.

## Publication and restart

Create a fresh Host Document draft for each report. During
`workspace.outputs.prepare`, the API validates the references inside a SQLite
write transaction, reserves the verified ones and stages report metadata in
`alphalab.db`. The Host commits the three workspace outputs and the draft's
publication marker together. The marker carries a receipt in the Document
content. The report body stays in the Host.

On workspace read, the API matches the Document ID and receipt, returns the
staged provenance and confirms the exact reservations covered by that receipt.
This also handles a restart between Host commit and the first read. A rejected
Host batch leaves a draft and unconfirmed reservations. Reading an older
report still retrieves that report's publication metadata. Opening Evidence
performs a fresh validation against the records currently available.

## Search, comparison, and navigation

Reports can be searched by title, body, ID, project, reference kind, factor path and
factor lifecycle status. Filters cover project, reference availability, asset type, and
factor status. Comparison shows verified/missing/unavailable states, factor sample and
IC, backtest code revisions and execution settings. It exports both reports and their
validation snapshots. Different projects, samples, costs, or invalid references are
called out instead of treated as comparable.

Evidence links first select the owning project. Source links open the exact historical
revision; factor links open the selected evidence; backtest links open the saved run.
For an experiment or trial, **View results** selects the owning project and
shows its recorded trials in the report. A trial link shows just that trial.
Select the saved backtest ID to open its historical result. Viewing records
does not schedule research.

## Reproduce the checks

- Run `PYTHONPATH=. python scripts/demo_issue17.py` for the disposable,
  repository-only fixture covering source restoration, factor evidence and
  legacy unlinked references.
- The [frozen momentum and publication walkthrough](research-report-replay.md)
  runs actual backtests, publishes reports through the local Host and reopens
  them after restarting the Host and API. Use its experiment option to check
  the held-out trial, report navigation and historical replay in the built UI.
