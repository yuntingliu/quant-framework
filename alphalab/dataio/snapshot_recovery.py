"""Read-only verification of an offline runtime's snapshot evidence."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.runtime import read_acquisition_recipe
from alphalab.dataio.snapshot_references import stored_snapshot_ids
from alphalab.dataio.snapshots import SnapshotStore, _digest


def verify_snapshot_recovery(runtime_dir, *, expected=None):
    runtime = Path(runtime_dir)
    snapshots = runtime / "snapshots"
    identities = []
    sizes = {}
    recipe_versions = set()
    if not runtime.is_dir():
        raise DataLoadError("Runtime directory does not exist")
    if snapshots.exists() or snapshots.is_symlink():
        for directory in (snapshots, snapshots / "manifests", snapshots / "objects"):
            if directory.is_symlink() or not directory.is_dir():
                raise DataLoadError(f"Missing or invalid snapshot directory: {directory.name}")
        store = SnapshotStore(runtime)
        for path in sorted(store.manifests.iterdir()):
            if path.suffix != ".json" or path.is_symlink() or not path.is_file():
                raise DataLoadError(f"Unexpected snapshot manifest entry: {path.name}")
            manifest = store.manifest(path.stem)
            identities.append(path.stem)
            for entry in manifest["files"]:
                if manifest["version"] == 2:
                    recipe_versions.update(entry["acquisition"].get("recipe_versions", ()))
                digest = entry["sha256"]
                if digest not in sizes:
                    obj = store.objects / digest
                    if obj.is_symlink() or not obj.is_file() or _digest(obj) != digest:
                        raise DataLoadError(f"Missing or corrupt snapshot object: {digest}")
                    sizes[digest] = obj.stat().st_size
                if sizes[digest] != entry.get("bytes"):
                    raise DataLoadError(f"Snapshot object size differs from manifest {path.stem}: {digest}")

    available = set(identities)
    db_hashes = {}
    unpinned = 0
    ref_count = 0
    for relative in ("app/alphalab.db", "app/dataio.db", "snapshots/references.sqlite3"):
        path = runtime / relative
        if path.parent.is_symlink() or path.is_symlink():
            raise DataLoadError(f"Invalid database path: {relative}")
        if not path.exists():
            if relative == "app/dataio.db" and recipe_versions:
                raise DataLoadError("Missing acquisition recipe database: app/dataio.db")
            continue
        if not path.is_file() or path.stat().st_size == 0:
            raise DataLoadError(f"Invalid database file: {relative}")
        for suffix in ("-wal", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists() and sidecar.stat().st_size:
                raise DataLoadError(f"Use a checkpointed or SQLite backup copy of {relative}")
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise DataLoadError(f"Database integrity check failed: {relative}")
                if relative == "app/alphalab.db":
                    refs = stored_snapshot_ids(db)
                elif relative == "snapshots/references.sqlite3":
                    refs = db.execute("SELECT 'registered reports', snapshot_id FROM report_references")
                else:
                    for digest in sorted(recipe_versions):
                        if read_acquisition_recipe(db, digest) is None:
                            raise DataLoadError(f"Missing retained acquisition recipe: {digest}")
                    refs = ()
                for source, identity in refs:
                    if identity is None:
                        unpinned += source == "backtests"
                    elif identity not in available:
                        raise DataLoadError(f"Snapshot referenced by {source} is missing: {identity}")
                    else:
                        ref_count += 1
        except sqlite3.DatabaseError as exc:
            raise DataLoadError(f"Cannot verify {relative}: {exc}") from exc
        db_hashes[relative] = _digest(path)

    if not identities and not db_hashes:
        raise DataLoadError("No published snapshots or research databases found")
    inventory = json.dumps({"version": 1, "manifests": identities, "databases": db_hashes}, sort_keys=True).encode()
    checksum = hashlib.sha256(inventory).hexdigest()
    if expected is not None and checksum != expected:
        raise DataLoadError("Restored snapshot inventory differs from the supplied backup fingerprint")
    return {"manifests": len(identities), "verified_objects": len(sizes), "references": ref_count,
            "verified_recipes": len(recipe_versions), "unpinned_backtests": unpinned, "databases": sorted(db_hashes), "inventory_sha256": checksum}
