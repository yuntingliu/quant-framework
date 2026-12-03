# Runtime data snapshots

`SnapshotStore` preserves selected datasets as content-addressed partition files.
Unchanged files share one object. Capture holds all selected dataset read locks
in sorted order and publishes the manifest only after its objects are complete.
Files are copied, not hard-linked to mutable runtime partitions.

```python
from alphalab import SnapshotStore

snapshots = SnapshotStore()
manifest = snapshots.capture()  # All registered datasets; missing datasets stay absent.
with snapshots.open(manifest["id"]) as engine:
    bars = engine.get_bars(["000001.SZ"], "2024-01-01", "2024-03-29")
```

Use `alphalab data capture-snapshot` to publish a local snapshot and print the
`data_manifest_id` for the desktop or API. The output includes the partition count.
Use `--datasets` to limit capture. The manifest lists dataset IDs, relative paths,
sizes and hashes for complete partitions. It records capture time separately
from the effective and availability dates in the data. Each snapshot-backed run stores
a separate `provenance.data_read_trace` for the strategy, benchmark and attribution
reads. It records the relative paths and checksums submitted to the data reader,
partitions inspected to determine coverage, query operations, requested date or
quarter bounds and the min/max dates returned. A range can contain gaps.
Opening a snapshot verifies the manifest and every copied object, then supplies
the runtime engine over an isolated temporary view. Missing/corrupt data fails; current
runtime data is never substituted. The engine must stay inside the context manager.
Temporary reads use additional disk space and are removed on normal exit.

For frozen data, point-in-time instrument lookups use the latest observed slice
of each asset type on or before the event date and apply its listing intervals.
An ETF observation can remain current when a new stock slice arrives. Strategies,
execution callbacks and the default benchmark use dated observations. A future
correction to a delisting date affects settlement only after the correction is
observed. A master with no dated observations in or before the range cannot
support a frozen backtest. Live runs retain the listing-interval convention.

Backtest job and batch requests accept an optional `data_manifest_id`. The job
persists this ID with the pinned strategy/validation revisions, settings, and a
copy of the project's recipe draft. Execution verifies the snapshot covers the
required datasets and uses it for the strategy, benchmark, attribution and
validation. Missing/corrupt manifests are rejected at submission with HTTP 409;
missing/corrupt objects fail execution without falling back to current data.
Existing requests without an ID retain their current runtime-data behavior.

Saved backtest provenance includes the manifest, execution-time code fingerprint
and environment, and the submission-time recipe source/hash. The recipe is
explicitly marked `recorded_at_submission` or `not_recorded`: a draft at submission
does not prove which recipe acquired historical partitions. Code/environment
fingerprints describe execution; they do not restore an old executable environment.

Version 2 manifests attach acquisition evidence to each partition whose published
path and SHA-256 match the writer's record. It includes the last write time,
job ID when available, and recorded recipe hashes across merged writes. This
history describes writes to the partition rather than the origin of each row.
Unknown writers and untracked files are explicitly identified. The private
operations database retains the corresponding recipe sources. Version 1
manifests remain readable with their original IDs and carry no acquisition evidence.

In the desktop 验证与回测 workbench, paste an existing manifest ID into 数据快照 ID
under 回测样本 to run all selected strategies against that snapshot. Enter the dates
manually if the current runtime data is unavailable. Leave the snapshot field
empty to use current runtime data. Under 回测结果, select a snapshot-backed result
and choose 复现此回测. Confirm execution of the recorded local Python. The completed
job opens as a new history entry showing the snapshot ID, source run ID and whether
the code and environment fingerprints match the source run. Expand the evidence
details to inspect partition checksums, acquisition recipes and observed read ranges.

To submit the same replay through the API, call
`POST /api/backtests/{backtest_id}/replay` with
`{"confirm_python_execution": true}`. A successful submission returns a 202 job.
The new result keeps the original dates, project strategy, strategy and validation
revisions, settings, manifest and recorded recipe. Its provenance links back via
`replay_of`; the source result stays intact. Inputs cannot be overridden on this
endpoint. Unknown results return 404. An unpinned historical run or unavailable
frozen inputs return 409 before enqueueing. Submission and execution both check
source checksums, strategy entry points and their parameters, and data requirements.
If a snapshot object is lost after capture, the worker fails when it verifies it. A replay runs on the
installed engine; `replay_runtime.same_code` and `same_environment` compare its
fingerprints with the source run. These fields do not assert that outputs matched.

Storage stays under the private runtime directory's `snapshots/`. Do not commit
or publish snapshots. All published manifests and their objects are retained,
including those shared by runs or reports.

Report owners can register evidence through
`POST /api/data/snapshots/{id}/report-references` with `report_id` (a globally
qualified report identity) and `title`. Registration is durable and idempotent;
later revisions do not release earlier evidence. This is an additive retention
record, not proof that a report exists or that every report has been indexed.
`GET /api/data/snapshots/{id}/deletion-check` lists registered reports and blocking
reason codes. It also lists frozen backtest IDs, job IDs with their current state
(including queued, running and terminal jobs), and experiment IDs with the snapshot
status recorded in their protocols. An older `unverified` experiment is listed as
a historical reference; it does not establish that the experiment replayed the snapshot.

The check reads the workbench database in one read transaction. The
`research_indexes` fields report `available`, `not_initialized` or `unreadable`
for each source. Optional tables are never created or migrated by this check.
A malformed record flags its source as unreadable while other known matches are
still listed. When the issue #17 publication database is present, this read-only
check also lists reports from both reserved and confirmed references, including
reports that refer to a snapshot only through a backtest. Reservations appear
under the Conexus report ID; manual registrations may also supply a title.
`publication_index` distinguishes an available, uninitialized or unreadable
index. It describes the local database, not coverage of all historical reports.
`DELETE /api/data/snapshots/{id}` returns HTTP 409 with that check.
Even an empty reference list is blocked with `REFERENCE_COVERAGE_UNVERIFIED`:
Conexus can write reports outside this API, and historical runs/reports have not
been reconciled. There is deliberately no caller-supplied completeness flag or
reference-release endpoint. Selective deletion must wait for coordinated report
publication, historical reconciliation and live run/read protection.

`snapshots.collect_orphans()` previews unreachable objects from failed captures;
`snapshots.collect_orphans(confirm=True)` removes them. Cleanup shares the capture
publication lock, validates all published manifests and checks the known job,
run, experiment and report references. A dangling reference, unreadable index
or unexpected object aborts cleanup before deletion. It never deletes published manifests,
their objects, runtime partitions, or temporary read directories. It is not an
age-based retention policy. Atomic rename protects publication, but this increment
does not promise power-loss durability or automatic cleanup after process crashes.

The integration tests submit a batch through the API, change the live inputs, then
replay a saved result through the API. On synthetic runtime partitions they require
exact equality of returns, holdings, executions and validation output for both
the main strategy and a second strategy in the same project. The restore drill
replays a saved result from a separate backup without live partitions. Legacy
unpinned records retain their original provenance across migration. Follow the
[offline recovery guide](snapshot-recovery.md) to verify a private backup.

For real-provider acceptance, use a private copy of the runtime. Capture a
snapshot and run a backtest, update a partition that appears in its read trace,
then replay the saved result. Compare returns, holdings, executions and
validation output with the original. Record the comparison and any code or
environment differences. End-to-end validation with a real provider runtime is pending. Experiment
submission belongs to the #18 integration branch. Selective deletion of
published manifests still depends on authoritative historical report references
and coordinated publication. The focused PIT checks here cover the observed
fields and dates in the fixtures; the broader data-quality audit belongs to #14.
