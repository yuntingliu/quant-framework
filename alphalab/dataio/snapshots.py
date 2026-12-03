"""Content-addressed runtime snapshots with verified, isolated reads."""

import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from alphalab.dataio.catalog import DATASETS, DataCatalog
from alphalab.dataio.engine import create_runtime_engine
from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.read_trace import SnapshotReadTrace
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.snapshot_references import check_gc_references, read_snapshot_references
from alphalab.utils.paths import RUNTIME_DIR


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_publication(value):
    if value == {"status": "unrecorded"}:
        return True
    if not isinstance(value, dict) or value.get("status") != "recorded":
        return False
    versions = value.get("recipe_versions")
    try:
        written_at = datetime.fromisoformat(value.get("written_at"))
    except (TypeError, ValueError):
        return False
    return (
        isinstance(versions, list)
        and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in versions)
        and isinstance(value.get("merged"), bool)
        and isinstance(value.get("includes_unattributed_writes"), bool)
        and (value.get("recipe_sha256") in versions or
             (value.get("recipe_sha256") is None and value["includes_unattributed_writes"]))
        and (value.get("job_id") is None or isinstance(value["job_id"], str))
        and written_at.tzinfo is not None
    )


class SnapshotStore:
    def __init__(self, runtime_root=None):
        self.runtime_root = Path(runtime_root) if runtime_root is not None else RUNTIME_DIR
        self.root = self.runtime_root / "snapshots"
        self.objects = self.root / "objects"
        self.manifests = self.root / "manifests"
        self.objects.mkdir(parents=True, exist_ok=True)
        self.manifests.mkdir(parents=True, exist_ok=True)

    def register_report(self, identity, *, report_id, title):
        """Retain report evidence even when a later report revision omits it."""
        if not isinstance(report_id, str) or not report_id.strip():
            raise ValueError("report_id is required")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("report title is required")
        runtime = RuntimeStore(self.runtime_root)
        with runtime.dataset_lock("snapshot-publication", timeout_seconds=30):
            self.manifest(identity)
            with self._references() as connection:
                connection.execute(
                    "INSERT INTO report_references VALUES (?, ?, ?) "
                    "ON CONFLICT(snapshot_id, report_id) DO UPDATE SET title=excluded.title",
                    (identity, report_id, title),
                )

    @contextmanager
    def _references(self):
        connection = sqlite3.connect(self.root / "references.sqlite3")
        try:
            with connection:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS report_references ("
                    "snapshot_id TEXT NOT NULL, report_id TEXT NOT NULL, title TEXT NOT NULL, "
                    "PRIMARY KEY(snapshot_id, report_id))"
                )
                yield connection
        finally:
            connection.close()

    def deletion_check(self, identity):
        self.manifest(identity)
        reports = {}
        manual_db = self.root / "references.sqlite3"
        if manual_db.exists():
            try:
                with closing(sqlite3.connect(manual_db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                    for report_id, title in connection.execute(
                        "SELECT report_id, title FROM report_references WHERE snapshot_id=?", (identity,),
                    ):
                        reports[report_id] = {"report_id": report_id, "title": title}
            except sqlite3.DatabaseError as exc:
                raise DataLoadError("Cannot read local report references; deletion blocked") from exc

        references, statuses = read_snapshot_references(self.runtime_root / "app" / "alphalab.db", identity)
        for reservation in references["reports"]:
            report_id = reservation["report_id"]
            report = reports.setdefault(report_id, {"report_id": report_id, "title": None})
            report.setdefault("reservation_statuses", []).append(reservation["status"])

        reasons = ["REPORT_REFERENCES_EXIST"] if reports else []
        for name, reason in (("backtests", "BACKTEST_REFERENCES_EXIST"), ("jobs", "JOB_REFERENCES_EXIST"),
                             ("experiments", "EXPERIMENT_REFERENCES_EXIST")):
            if references[name]:
                reasons.append(reason)
        reasons.append("REFERENCE_COVERAGE_UNVERIFIED")
        return {
            "snapshot_id": identity, "can_delete": False, "reasons": reasons,
            "reports": [reports[key] for key in sorted(reports)],
            "publication_index": statuses.pop("reports"),
            "backtests": [row["id"] for row in references["backtests"]],
            "jobs": references["jobs"], "experiments": references["experiments"],
            "research_indexes": statuses,
        }

    def capture(self, datasets=None):
        runtime = RuntimeStore(self.runtime_root)
        names = sorted(set(DATASETS if datasets is None else datasets))
        if not names:
            raise ValueError("snapshot requires at least one dataset")
        for name in names:
            runtime.catalog.spec(name)
        with runtime.dataset_lock("snapshot-publication", timeout_seconds=30), ExitStack() as locks:
            for name in names:
                locks.enter_context(runtime.dataset_read_lock(name))
            files = []
            for name in names:
                publications = runtime.operations.partition_publications(name)
                for source in runtime.catalog.files(name):
                    if source.is_symlink() or not source.resolve().is_relative_to(self.runtime_root.resolve()):
                        raise DataLoadError("Snapshot source escapes runtime root")
                    digest = _digest(source)
                    target = self.objects / digest
                    if target.exists():
                        if _digest(target) != digest:
                            raise DataLoadError(f"Corrupt snapshot object: {digest}")
                    else:
                        with tempfile.NamedTemporaryFile(dir=self.objects, delete=False) as stream:
                            temporary = Path(stream.name)
                        try:
                            shutil.copyfile(source, temporary)
                            if _digest(temporary) != digest:
                                raise DataLoadError("Partition changed during snapshot capture")
                            temporary.replace(target)
                        finally:
                            temporary.unlink(missing_ok=True)
                    relative = source.relative_to(self.runtime_root).as_posix()
                    acquisition = publications.get((relative, digest), {"status": "unrecorded"})
                    if not _valid_publication(acquisition):
                        raise DataLoadError(f"Invalid acquisition record: {relative}")
                    files.append({"dataset": name, "path": relative, "sha256": digest,
                                  "bytes": source.stat().st_size, "acquisition": acquisition})
            manifest = {"version": 2, "captured_at": datetime.now(timezone.utc).isoformat(),
                        "scope": "complete_dataset_partitions", "datasets": names, "files": files}
            payload = _encoded(manifest)
            identity = hashlib.sha256(payload).hexdigest()
            with tempfile.NamedTemporaryFile(dir=self.manifests, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
            try:
                temporary.replace(self.manifests / f"{identity}.json")
            finally:
                temporary.unlink(missing_ok=True)
        return {"id": identity, **manifest}

    def manifest(self, identity):
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise ValueError("invalid snapshot ID")
        path = self.manifests / f"{identity}.json"
        try:
            payload = path.read_bytes()
            if path.is_symlink() or hashlib.sha256(payload).hexdigest() != identity:
                raise DataLoadError(f"Corrupt snapshot manifest: {identity}")
            manifest = json.loads(payload)
            if manifest["version"] not in (1, 2):
                raise DataLoadError("Unsupported snapshot version")
            catalog = DataCatalog(self.runtime_root)
            for name in manifest["datasets"]:
                catalog.spec(name)
            seen = set()
            for entry in manifest["files"]:
                if manifest["version"] == 2 and not _valid_publication(entry["acquisition"]):
                    raise DataLoadError("Invalid snapshot acquisition record")
                relative = Path(entry["path"])
                dataset = entry["dataset"]
                if (dataset not in manifest["datasets"] or relative.is_absolute() or ".." in relative.parts
                        or not relative.is_relative_to(catalog.spec(dataset).relative_path)
                        or relative.suffix != ".parquet" or entry["path"] in seen
                        or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
                    raise DataLoadError("Invalid snapshot partition entry")
                seen.add(entry["path"])
            return {"id": identity, **manifest}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DataLoadError(f"Missing or invalid snapshot manifest: {identity}") from exc

    @contextmanager
    def open(self, identity):
        manifest = self.manifest(identity)
        with tempfile.TemporaryDirectory(prefix="snapshot-", dir=self.root) as directory:
            root = Path(directory)
            for entry in manifest["files"]:
                source = self.objects / entry["sha256"]
                target = root / entry["path"]
                try:
                    if source.is_symlink():
                        raise DataLoadError("Snapshot objects cannot be symlinks")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    if target.stat().st_size != entry["bytes"] or _digest(target) != entry["sha256"]:
                        raise DataLoadError(f"Corrupt snapshot object: {entry['sha256']}")
                except OSError as exc:
                    raise DataLoadError(f"Missing snapshot object: {entry['sha256']}") from exc
            yield create_runtime_engine(root, strict_instrument_asof=True, read_trace=SnapshotReadTrace(root, manifest))

    def collect_orphans(self, *, confirm=False):
        """Retain every published manifest; remove only unreachable objects."""
        runtime = RuntimeStore(self.runtime_root)
        with runtime.dataset_lock("snapshot-publication", timeout_seconds=30):
            manifest_ids = set()
            referenced = set()
            for path in self.manifests.iterdir():
                if path.suffix != ".json":
                    raise DataLoadError("Unexpected manifest file; cleanup aborted")
                referenced.update(entry["sha256"] for entry in self.manifest(path.stem)["files"])
                manifest_ids.add(path.stem)
            check_gc_references(self.runtime_root, manifest_ids)
            candidates = sorted(path.name for path in self.objects.iterdir()
                                if path.name not in referenced)
            for name in candidates:
                path = self.objects / name
                if not re.fullmatch(r"[0-9a-f]{64}", name) or path.is_symlink() or not path.is_file():
                    raise DataLoadError("Unexpected snapshot object; cleanup aborted")
            if confirm:
                for name in candidates:
                    (self.objects / name).unlink()
            return {"objects": candidates, "deleted": confirm}
