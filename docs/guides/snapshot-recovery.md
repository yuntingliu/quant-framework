# Verify an offline snapshot restore

Stop writers before assembling the private backup. Preserve the published
`snapshots/manifests/` and `snapshots/objects/` trees together with
`app/alphalab.db`, `app/dataio.db` and `snapshots/references.sqlite3` when present.
Use SQLite's backup API for these databases or checkpoint them before a cold copy.
A database copied without pending WAL or journal contents can lose committed rows.
The Linux deploy script backs up the application database only. Keep the Conexus
report files and any external evidence in their owner’s backup as well.

1. Run `alphalab data verify-snapshots /path/to/private-backup`. Save its
   `inventory_sha256` separately with the backup record.
2. Restore to a separate directory and run
   `alphalab data verify-snapshots /path/to/restored --expect-inventory DIGEST`
   before opening the application. Use byte-identical copies of the backup's
   SQLite images for this comparison.
3. In an isolated instance pointed at the restored directory, replay a pinned
   result and compare its returns, holdings, executions and validation output
   with the original. Application startup and replay can change database bytes,
   so run the inventory check first.

The verifier checks the identities of published manifests, hashes each referenced
object once, compares its stored size, and checks the known snapshot pointers in
backtests, jobs, experiments and reports. For version 2 manifests it also verifies
each referenced acquisition recipe against its retained UTF-8 source in
`app/dataio.db`, including earlier recipes that contributed to a merged partition.
Version 1 manifests carry no acquisition recipe references. The inventory covers manifest IDs and
the named database images. Unreferenced objects, live partitions and report files
outside those stores are outside the inventory. A matching fingerprint establishes
agreement with that backup. Record the fingerprint when the backup is made to
detect loss of an unreferenced manifest or an entire optional database on restore.

Legacy unpinned backtests are counted and keep their original provenance.
Verification opens databases read-only and does not create a snapshot store for
legacy installations. The executable restore drill uses synthetic private data:

```sh
python -m pytest -q tests/dataio/test_snapshot_recovery.py tests/dataio/test_snapshots.py -k 'recover or restor'
```
