"""Partitioned parquet storage and local data-operation state."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from uuid import uuid4

import pandas as pd
import pyarrow.parquet as pq

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from alphalab.dataio.catalog import DataCatalog
from alphalab.dataio.errors import DataLoadError, MissingDataError
from alphalab.dataio.io_utils import atomic_write_parquet
from alphalab.utils.paths import RUNTIME_DIR


def _acquire_file_lock(descriptor: int, *, shared: bool = False) -> None:
    """Acquire a non-blocking OS lock that the kernel releases when a worker dies."""

    if os.name == "nt":
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        mode = msvcrt.LK_NBRLCK if shared else msvcrt.LK_NBLCK
        msvcrt.locking(descriptor, mode, 1)
        return
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)


def _release_file_lock(descriptor: int) -> None:
    if os.name == "nt":
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(descriptor, fcntl.LOCK_UN)


_OPERATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    watermark TEXT,
    rows INTEGER NOT NULL DEFAULT 0,
    files INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS partitions (
    dataset_id TEXT NOT NULL,
    path TEXT PRIMARY KEY,
    rows INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    min_date TEXT,
    max_date TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_jobs (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    request_json TEXT NOT NULL,
    progress INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_checkpoints (
    job_id TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    checkpoint TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (job_id, dataset_id)
);
CREATE TABLE IF NOT EXISTS quality_runs (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL,
    status TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS data_recipe_drafts (
    project_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    selected_template_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS data_recipe_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS readiness_reports (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    status TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readiness_project
    ON readiness_reports(project_id, created_at DESC);
CREATE TABLE IF NOT EXISTS repair_runs (
    id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL,
    status TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_repair_report
    ON repair_runs(report_id, created_at DESC);
"""


class _ProcessReadWriteLock:
    """Coordinate shared readers and one writer before taking the OS lock."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def acquire(self, *, shared: bool, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + timeout_seconds
        with self._condition:
            if not shared:
                self._waiting_writers += 1
            try:
                while (
                    self._writer
                    or (shared and self._waiting_writers > 0)
                    or (not shared and self._readers > 0)
                ):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(timeout=remaining)
                if shared:
                    self._readers += 1
                else:
                    self._writer = True
                return True
            finally:
                if not shared:
                    self._waiting_writers -= 1

    def release(self, *, shared: bool) -> None:
        with self._condition:
            if shared:
                self._readers -= 1
            else:
                self._writer = False
            self._condition.notify_all()


_PROCESS_LOCKS: dict[str, _ProcessReadWriteLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()
_STAGED_BARS: ContextVar[tuple[Path, list[pd.DataFrame]] | None] = ContextVar(
    "staged_bars", default=None
)
_UNCHANGED_TEMPLATE_ID = object()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_error(exc: BaseException) -> str:
    text = str(exc)
    for marker in ("RQ_PASSWORD=", "password="):
        if marker in text:
            text = text.split(marker, 1)[0] + marker + "***"
    return text[:2000]


class OperationsStore:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root is not None else RUNTIME_DIR
        self.path = self.root / "app" / "dataio.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_OPERATIONS_SCHEMA)
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(data_recipe_drafts)")
            }
            if "selected_template_id" not in columns:
                connection.execute(
                    "ALTER TABLE data_recipe_drafts ADD COLUMN selected_template_id TEXT"
                )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # SQLite's transaction context alone leaves a file handle open on Windows.
        connection = sqlite3.connect(str(self.path), timeout=30)
        try:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection
        finally:
            connection.close()

    def try_claim(self, lane: str) -> ExitStack | None:
        """Keep the kernel lock through execution, including transfer to an executor."""

        with ExitStack() as owner:
            try:
                owner.enter_context(RuntimeStore(self.root).dataset_lock(lane))
            except DataLoadError:
                return None
            return owner.pop_all()

    def mark_interrupted(self) -> int:
        owner = self.try_claim("sync-job-queue")
        if owner is None:
            return 0
        with owner, self._connect() as connection:
            cursor = connection.execute(
                """UPDATE sync_jobs
                   SET status='interrupted', finished_at=?, message='Service restarted'
                   WHERE status IN ('queued', 'running')""",
                (_now(),),
            )
            return int(cursor.rowcount)

    def recover_jobs(self) -> list[dict]:
        """Requeue only unowned ordinary work, preserving persisted checkpoints."""

        owner = self.try_claim("sync-job-queue")
        if owner is None:
            return []
        with owner:
            return self._recover_owned(requeue=True)

    def _recover_owned(self, *, requeue: bool) -> list[dict]:
        # A repair must verify its live evidence before each submission. Do not
        # automatically replay an orphaned step outside its original coordinator.
        recovered = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT * FROM sync_jobs
                   WHERE status IN ('queued', 'running')
                   ORDER BY created_at, id"""
            ).fetchall()
            for row in rows:
                job = self._job_dict(row)
                request = job["request"]
                # Before coordinators marked their jobs, an explicit force-sync
                # and a targeted repair had identical persisted requests. Neither
                # can safely be resumed as an ordinary overwrite after upgrade.
                ambiguous_force = (
                    not request.get("kind") and request.get("force")
                    and request.get("symbols") and request.get("start") and request.get("end")
                )
                if job["cancel_requested"]:
                    status, message = "cancelled", "Cancelled during restart"
                elif ambiguous_force:
                    status, message = "interrupted", "Confirm the legacy forced request again"
                elif request.get("kind") == "readiness_repair" or request.get("bar_repair_as_of"):
                    status, message = "interrupted", "Refresh readiness before retrying repair"
                elif requeue:
                    status, message = "queued", "Recovered after service restart"
                    recovered.append(job)
                else:
                    continue
                connection.execute(
                    """UPDATE sync_jobs SET status=?, started_at=NULL, finished_at=?,
                              message=?, error=NULL WHERE id=?""",
                    (status, None if status == "queued" else _now(), message, job["id"]),
                )
        return recovered

    @staticmethod
    def _ensure_idle(connection: sqlite3.Connection) -> None:
        active = connection.execute(
            "SELECT id FROM sync_jobs WHERE status IN ('queued', 'running') LIMIT 1"
        ).fetchone()
        if active:
            raise DataLoadError(f"An RQ sync job is already active: {active['id']}")

    def create_job(
        self, request: dict[str, Any], *, source: str = "rq", exclusive: bool = False
    ) -> str:
        job_id = uuid4().hex[:16]
        with self._connect() as connection:
            if exclusive:
                connection.execute("BEGIN IMMEDIATE")
                self._ensure_idle(connection)
            connection.execute(
                """INSERT INTO sync_jobs
                   (id, source, status, request_json, created_at)
                   VALUES (?, ?, 'queued', ?, ?)""",
                (job_id, source, json.dumps(request, sort_keys=True), _now()),
            )
        return job_id

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        progress: int | None = None,
        total: int | None = None,
        message: str | None = None,
        error: str | None = None,
    ) -> None:
        values: dict[str, Any] = {}
        if status is not None:
            values["status"] = status
            if status == "running":
                values["started_at"] = _now()
            if status in {"succeeded", "failed", "cancelled", "interrupted"}:
                values["finished_at"] = _now()
        if progress is not None:
            values["progress"] = progress
        if total is not None:
            values["total"] = total
        if message is not None:
            values["message"] = message
        if error is not None:
            values["error"] = error
        if not values:
            return
        assignments = ", ".join(f"{name}=?" for name in values)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE sync_jobs SET {assignments} WHERE id=? AND status IN ('queued','running')",
                (*values.values(), job_id),
            )

    def replace_job_request(self, job_id: str, request: dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE sync_jobs SET request_json=? WHERE id=?",
                (json.dumps(request, sort_keys=True), job_id),
            )

    def get_job(self, job_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM sync_jobs WHERE id=?", (job_id,)).fetchone()
        return self._job_dict(row) if row else None

    def list_jobs(self, limit: int = 50) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM sync_jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._job_dict(row) for row in rows]

    @staticmethod
    def _job_dict(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["request"] = json.loads(item.pop("request_json"))
        item["cancel_requested"] = bool(item["cancel_requested"])
        return item

    def request_cancel(self, job_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE sync_jobs SET cancel_requested=1
                   WHERE id=? AND status IN ('queued', 'running')""",
                (job_id,),
            )
            return cursor.rowcount > 0

    def is_cancel_requested(self, job_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT cancel_requested FROM sync_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
        return bool(row and row[0])

    def save_checkpoint(self, job_id: str, dataset: str, checkpoint: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO sync_checkpoints (job_id, dataset_id, checkpoint, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(job_id, dataset_id) DO UPDATE SET
                   checkpoint=excluded.checkpoint, updated_at=excluded.updated_at""",
                (job_id, dataset, checkpoint, _now()),
            )

    def record_partition(
        self,
        dataset: str,
        path: Path,
        rows: int,
        *,
        min_date: str | None,
        max_date: str | None,
    ) -> None:
        self.record_partitions(dataset, [(path, rows, min_date, max_date)])

    def record_partitions(
        self, dataset: str, entries: list[tuple[Path, int, str | None, str | None]]
    ) -> None:
        """Commit the derived inventory for all touched partitions together."""
        with self._connect() as connection:
            connection.executemany(
                """INSERT INTO partitions
                   (dataset_id, path, rows, sha256, min_date, max_date, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(path) DO UPDATE SET
                   rows=excluded.rows, sha256=excluded.sha256,
                   min_date=excluded.min_date, max_date=excluded.max_date,
                   updated_at=excluded.updated_at""",
                (
                    (dataset, path.relative_to(self.root).as_posix(), rows, _sha256(path),
                     minimum, maximum, _now())
                    for path, rows, minimum, maximum in entries
                ),
            )
            summary = connection.execute(
                """SELECT COUNT(*) AS files, COALESCE(SUM(rows), 0) AS rows,
                          MIN(min_date) AS min_date, MAX(max_date) AS max_date
                   FROM partitions WHERE dataset_id=?""",
                (dataset,),
            ).fetchone()
            connection.execute(
                """INSERT INTO datasets (id, status, watermark, rows, files, updated_at, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET status=excluded.status,
                   watermark=excluded.watermark, rows=excluded.rows, files=excluded.files,
                   updated_at=excluded.updated_at, error=excluded.error""",
                (
                    dataset,
                    "ready",
                    summary["max_date"],
                    int(summary["rows"]),
                    int(summary["files"]),
                    _now(),
                    None,
                ),
            )

    def dataset_status(self, dataset: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM datasets WHERE id=?",
                (dataset,),
            ).fetchone()
        return dict(row) if row else None

    def partition_count(self, dataset: str) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM partitions WHERE dataset_id=?",
                (dataset,),
            ).fetchone()
        return int(row[0]) if row else 0

    def reconcile_partitions(
        self,
        dataset: str,
        entries: list[tuple[Path, int, str | None, str | None]],
    ) -> dict[str, Any]:
        """Replace one dataset's derived partition inventory atomically."""

        now = _now()
        with self._connect() as connection:
            connection.execute("DELETE FROM partitions WHERE dataset_id=?", (dataset,))
            for path, rows, min_date, max_date in entries:
                relative = path.relative_to(self.root).as_posix()
                connection.execute(
                    """INSERT INTO partitions
                       (dataset_id, path, rows, sha256, min_date, max_date, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        dataset,
                        relative,
                        int(rows),
                        _sha256(path),
                        min_date,
                        max_date,
                        now,
                    ),
                )
            summary = connection.execute(
                """SELECT COUNT(*) AS files, COALESCE(SUM(rows), 0) AS rows,
                          MIN(min_date) AS min_date, MAX(max_date) AS max_date
                   FROM partitions WHERE dataset_id=?""",
                (dataset,),
            ).fetchone()
            status = "ready" if int(summary["files"]) else "missing"
            connection.execute(
                """INSERT INTO datasets (id, status, watermark, rows, files, updated_at, error)
                   VALUES (?, ?, ?, ?, ?, ?, NULL)
                   ON CONFLICT(id) DO UPDATE SET status=excluded.status,
                   watermark=excluded.watermark, rows=excluded.rows, files=excluded.files,
                   updated_at=excluded.updated_at, error=NULL""",
                (
                    dataset,
                    status,
                    summary["max_date"],
                    int(summary["rows"]),
                    int(summary["files"]),
                    now,
                ),
            )
        result = self.dataset_status(dataset)
        assert result is not None
        return result

    def watermark(self, dataset: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT watermark FROM datasets WHERE id=?",
                (dataset,),
            ).fetchone()
        return str(row[0]) if row and row[0] else None

    def record_quality(self, dataset: str, report: dict) -> str:
        run_id = uuid4().hex[:16]
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO quality_runs
                   (id, dataset_id, status, report_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (run_id, dataset, report["status"], json.dumps(report), _now()),
            )
        return run_id

    def record_readiness(self, report: dict) -> str:
        """Persist one scoped readiness report and return its identifier."""

        report_id = str(report.get("report_id") or uuid4().hex[:16])
        payload = {**report, "report_id": report_id}
        scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO readiness_reports
                   (id, project_id, rule_version, status, scope_json, report_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    report_id,
                    str(scope.get("project_id") or ""),
                    str(payload.get("rule_version") or ""),
                    str(payload.get("status") or "partial"),
                    json.dumps(scope, sort_keys=True),
                    json.dumps(payload, sort_keys=True),
                    _now(),
                ),
            )
        return report_id

    def get_readiness(self, report_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT report_json FROM readiness_reports WHERE id=?",
                (str(report_id),),
            ).fetchone()
        return json.loads(row["report_json"]) if row else None

    def list_readiness(self, project_id: str | None = None, limit: int = 20) -> list[dict]:
        query = "SELECT report_json FROM readiness_reports"
        params: tuple[Any, ...]
        if project_id:
            query += " WHERE project_id=?"
            params = (str(project_id), int(limit))
        else:
            params = (int(limit),)
        query += " ORDER BY created_at DESC LIMIT ?"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [json.loads(row["report_json"]) for row in rows]

    @contextmanager
    def repair_owner(self, report_id: str, plan: dict) -> Iterator[str]:
        """Reserve the coordinator until completion, even across API worker handoff."""

        owner = self.try_claim("repair-run")
        if owner is None:
            raise DataLoadError("A repair is already running. Wait for its result")
        with owner:
            self._interrupt_unowned_repairs()
            queue = self.try_claim("sync-job-queue")
            if queue is None:
                raise DataLoadError("An RQ sync job is already active. Wait for its result")
            with queue:
                self._recover_owned(requeue=False)
                repair_id = self.create_repair(report_id, plan)
            try:
                yield repair_id
            except BaseException:
                self.update_repair(repair_id, status="interrupted", finished=True)
                raise

    def create_repair(self, report_id: str, plan: dict, *, status: str = "running") -> str:
        repair_id = uuid4().hex[:16]
        with self._connect() as connection:
            if status == "running":
                # Atomically reserve one repair, including across API and CLI callers.
                connection.execute("BEGIN IMMEDIATE")
                active = connection.execute(
                    "SELECT 1 FROM repair_runs WHERE status='running' LIMIT 1"
                ).fetchone()
                if active:
                    raise DataLoadError("A repair is already running. Wait for its result")
                self._ensure_idle(connection)
                if plan.get("digest") and connection.execute(
                    """SELECT 1 FROM repair_runs WHERE report_id=? AND status='succeeded'
                       AND json_extract(plan_json, '$.digest')=? LIMIT 1""",
                    (str(report_id), plan["digest"]),
                ).fetchone():
                    raise DataLoadError("Repair already completed. Refresh the readiness report")
            connection.execute(
                """INSERT INTO repair_runs
                   (id, report_id, status, plan_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (repair_id, str(report_id), status, json.dumps(plan, sort_keys=True), _now()),
            )
        return repair_id

    def update_repair(
        self,
        repair_id: str,
        *,
        status: str,
        result: dict | None = None,
        finished: bool = False,
    ) -> None:
        values: dict[str, Any] = {"status": status}
        if result is not None:
            values["result_json"] = json.dumps(result, sort_keys=True)
        if finished:
            values["finished_at"] = _now()
        assignments = ", ".join(f"{name}=?" for name in values)
        with self._connect() as connection:
            connection.execute(
                f"UPDATE repair_runs SET {assignments} WHERE id=? AND status='running'",
                (*values.values(), str(repair_id)),
            )

    def mark_interrupted_repairs(self) -> int:
        """An active API or CLI coordinator holds the same lock throughout its run."""

        owner = self.try_claim("repair-run")
        if owner is None:
            return 0
        with owner:
            return self._interrupt_unowned_repairs()

    def _interrupt_unowned_repairs(self) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE repair_runs SET status='interrupted', finished_at=?
                   WHERE status='running'""",
                (_now(),),
            )
            return int(cursor.rowcount)

    def get_repair(self, repair_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM repair_runs WHERE id=?",
                (str(repair_id),),
            ).fetchone()
        return self._repair_dict(row) if row else None

    def list_repairs(self, report_id: str | None = None, limit: int = 20) -> list[dict]:
        query = "SELECT * FROM repair_runs"
        params: tuple[Any, ...]
        if report_id:
            query += " WHERE report_id=?"
            params = (str(report_id), int(limit))
        else:
            params = (int(limit),)
        query += " ORDER BY created_at DESC LIMIT ?"
        with self._connect() as connection:
            rows = connection.execute(query, params).fetchall()
        return [self._repair_dict(row) for row in rows]

    @staticmethod
    def _repair_dict(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["plan"] = json.loads(item.pop("plan_json"))
        raw_result = item.pop("result_json")
        item["result"] = json.loads(raw_result) if raw_result else None
        return item

    def get_recipe_draft(self, project_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM data_recipe_drafts WHERE project_id=?",
                (str(project_id),),
            ).fetchone()
        return dict(row) if row else None

    def save_recipe_draft(
        self,
        project_id: str,
        source: str,
        *,
        expected_source_sha256: str | None = None,
        selected_template_id: str | None | object = _UNCHANGED_TEMPLATE_ID,
    ) -> dict[str, Any]:
        project = str(project_id).strip()
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        now = _now()
        with self._connect() as connection:
            current = connection.execute(
                "SELECT source_sha256, selected_template_id "
                "FROM data_recipe_drafts WHERE project_id=?",
                (project,),
            ).fetchone()
            if (
                current is not None
                and expected_source_sha256 is not None
                and current["source_sha256"] != expected_source_sha256
            ):
                raise RuntimeError("data recipe draft changed since it was loaded")
            if selected_template_id is _UNCHANGED_TEMPLATE_ID:
                selected = current["selected_template_id"] if current is not None else None
            else:
                selected = str(selected_template_id).strip() if selected_template_id else None
            connection.execute(
                """INSERT INTO data_recipe_drafts
                   (project_id, source, source_sha256, selected_template_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id) DO UPDATE SET
                   source=excluded.source,
                   source_sha256=excluded.source_sha256,
                   selected_template_id=excluded.selected_template_id,
                   updated_at=excluded.updated_at""",
                (project, source, digest, selected, now, now),
            )
        result = self.get_recipe_draft(project)
        assert result is not None
        return result

    def delete_recipe_draft(self, project_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM data_recipe_drafts WHERE project_id=?",
                (str(project_id).strip(),),
            )
        return bool(cursor.rowcount)

    def list_recipe_templates(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM data_recipe_templates ORDER BY updated_at DESC, name"
            ).fetchall()
        return [dict(row) for row in rows]

    def save_recipe_template(
        self,
        template_id: str,
        *,
        name: str,
        description: str,
        source: str,
    ) -> dict[str, Any]:
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        now = _now()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO data_recipe_templates
                   (id, name, description, source, source_sha256, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (template_id, name, description, source, digest, now, now),
            )
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM data_recipe_templates WHERE id=?",
                (template_id,),
            ).fetchone()
        assert row is not None
        return dict(row)

    def get_recipe_template(self, template_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM data_recipe_templates WHERE id=?",
                (str(template_id),),
            ).fetchone()
        return dict(row) if row else None

    def delete_recipe_template(self, template_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM data_recipe_templates WHERE id=?",
                (str(template_id),),
            )
            return cursor.rowcount > 0


class RuntimeStore:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root is not None else RUNTIME_DIR
        self.catalog = DataCatalog(self.root)
        self.operations = OperationsStore(self.root)

    @contextmanager
    def _dataset_lock(
        self,
        dataset: str,
        *,
        shared: bool,
        timeout_seconds: float,
    ) -> Iterator[None]:
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must not be negative")
        # POSIX flock provides real shared locks. The Windows fallback remains
        # exclusive because msvcrt byte-range read locks do not compose across
        # multiple descriptors in one process.
        lock_shared = shared and os.name != "nt"
        key = f"{self.root.resolve()}::{dataset}"
        with _PROCESS_LOCKS_GUARD:
            process_lock = _PROCESS_LOCKS.setdefault(key, _ProcessReadWriteLock())
        deadline = time.monotonic() + timeout_seconds
        if not process_lock.acquire(shared=lock_shared, timeout_seconds=timeout_seconds):
            raise DataLoadError(f"Dataset is already being written: {dataset}")
        lock_path = self.root / ".locks" / f"{dataset.replace('.', '_')}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor: int | None = None
        file_locked = False
        try:
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR)
            while True:
                try:
                    _acquire_file_lock(descriptor, shared=lock_shared)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        os.close(descriptor)
                        descriptor = None
                        raise DataLoadError(
                            f"Dataset is locked by another process: {dataset}"
                        ) from exc
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            file_locked = True
            if not shared:
                payload = str(os.getpid()).encode("ascii")
                os.lseek(descriptor, 0, os.SEEK_SET)
                os.write(descriptor, payload)
                os.ftruncate(descriptor, len(payload))
            yield
        finally:
            try:
                if descriptor is not None:
                    try:
                        if file_locked:
                            _release_file_lock(descriptor)
                    finally:
                        os.close(descriptor)
            finally:
                process_lock.release(shared=lock_shared)

    @contextmanager
    def dataset_lock(
        self,
        dataset: str,
        *,
        timeout_seconds: float = 0.0,
    ) -> Iterator[None]:
        """Take an exclusive dataset lock for an atomic write."""

        with self._dataset_lock(
            dataset,
            shared=False,
            timeout_seconds=timeout_seconds,
        ):
            yield

    @contextmanager
    def dataset_read_lock(
        self,
        dataset: str,
        *,
        timeout_seconds: float = 30.0,
    ) -> Iterator[None]:
        """Keep a dataset stable while allowing concurrent backtest readers."""

        with self._dataset_lock(
            dataset,
            shared=True,
            timeout_seconds=timeout_seconds,
        ):
            yield

    def read(self, dataset: str) -> pd.DataFrame:
        files = self.catalog.files(dataset)
        if not files:
            raise MissingDataError(f"Runtime dataset is missing: {dataset}")
        try:
            return pd.concat((pd.read_parquet(path) for path in files), ignore_index=True)
        except Exception as exc:
            raise DataLoadError(
                f"Could not read runtime dataset {dataset}: {_safe_error(exc)}"
            ) from exc

    @contextmanager
    def stage_bar_writes(self, chunks: list[pd.DataFrame]) -> Iterator[None]:
        """Defer same-context RuntimeStore writes from injected submit/wait adapters."""
        token = _STAGED_BARS.set((self.root.resolve(), chunks))
        try:
            yield
        finally:
            _STAGED_BARS.reset(token)

    @contextmanager
    def _insert_repair_bars(self, frame: pd.DataFrame) -> Iterator[None]:
        """Publish only validated, missing rows while the caller owns the bar lock.

        A file replacement is atomic. Catchable errors during this step restore
        the old files. A process kill can leave a prefix of verified partitions,
        so no step checkpoint is issued until the caller has re-read the data.
        """
        dataset = "rq.bars"
        with TemporaryDirectory(dir=self.root, prefix=".bar-repair-") as directory:
            scratch = Path(directory)
            ready = []
            entries = []
            for i, (path, part) in enumerate(self._partitions(dataset, frame)):
                previous = pd.read_parquet(path) if path.exists() else None
                merged = part.reset_index(drop=True)
                if previous is not None:
                    # Do not deduplicate the old partition, even for other symbols.
                    # Columns absent on one side need nullable integers. Filling
                    # ordinary int64 with NaN otherwise rounds values above 2**53.
                    for source, other in ((previous, merged), (merged, previous)):
                        for column in source.columns.difference(other.columns):
                            dtype = source[column].dtype
                            if pd.api.types.is_integer_dtype(dtype):
                                kind = "UInt64" if pd.api.types.is_unsigned_integer_dtype(dtype) else "Int64"
                                source[column] = source[column].astype(kind)
                    merged = pd.concat([previous, merged], ignore_index=True)
                ordered = merged.sort_values(["date", "symbol"], kind="stable")
                temporary = scratch / f"{i}.parquet"
                atomic_write_parquet(ordered.reset_index(drop=True), temporary)
                # A dtype change on concat (e.g. int64 to float) must not lose old values.
                saved = pd.read_parquet(temporary)
                saved.index = ordered.index
                saved = saved.sort_index()
                for expected, actual in (
                    (previous, saved.iloc[:-len(part)]), (part, saved.iloc[-len(part):])
                ):
                    if expected is None:
                        continue
                    for column in expected.select_dtypes(include="integer"):
                        if pd.api.types.is_float_dtype(actual[column]):
                            # Do not let numpy compare two lossy float conversions.
                            if expected[column].tolist() != actual[column].tolist():
                                raise DataLoadError("BAR_PRECISION: integer metadata changed")
                    pd.testing.assert_frame_equal(
                        expected.reset_index(drop=True),
                        actual[expected.columns].reset_index(drop=True),
                        check_dtype=False, check_exact=True,
                    )
                backup = None
                if previous is not None:
                    backup = scratch / f"{i}.before"
                    try:
                        backup.hardlink_to(path)
                    except OSError:
                        shutil.copyfile(path, backup)
                ready.append((temporary, path, backup))
                entries.append((path, len(merged), *self._date_range(merged, "date")))
            published = []
            try:
                for temporary, path, backup in ready:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary.replace(path)
                    published.append((path, backup))
                yield
                self.operations.record_partitions(dataset, entries)
            except BaseException:
                for path, backup in reversed(published):
                    if backup is None:
                        path.unlink(missing_ok=True)
                    else:
                        os.replace(backup, path)
                raise

    def write(self, dataset: str, frame: pd.DataFrame) -> dict:
        if frame is None or frame.empty:
            raise MissingDataError(f"Refusing to overwrite {dataset} with an empty response")
        stage = _STAGED_BARS.get()
        if dataset == "rq.bars" and stage is not None and stage[0] == self.root.resolve():
            stage[1].append(frame.copy())
            return {"dataset": dataset, "written": [], "status": {"status": "staged"}}
        spec = self.catalog.spec(dataset)
        written: list[str] = []
        with self.dataset_lock(dataset):
            for path, part in self._partitions(dataset, frame):
                merged = part
                if path.exists():
                    previous = pd.read_parquet(path)
                    merged = pd.concat([previous, part], ignore_index=True)
                keys = [key for key in spec.key_columns if key in merged]
                if keys:
                    merged = merged.drop_duplicates(keys, keep="last")
                    merged = merged.sort_values(keys)
                atomic_write_parquet(merged.reset_index(drop=True), path)
                min_date, max_date = self._date_range(merged, spec.date_column)
                self.operations.record_partition(
                    dataset,
                    path,
                    len(merged),
                    min_date=min_date,
                    max_date=max_date,
                )
                written.append(str(path))
        files = self.catalog.files(dataset)
        if self.operations.partition_count(dataset) != len(files):
            status = self._reconcile_partition_inventory(dataset, files)
        else:
            status = self.operations.dataset_status(dataset) or self.catalog.status(dataset)
        return {"dataset": dataset, "written": written, "status": status}

    def watermarks(
        self,
        dataset: str,
        *,
        dimension: tuple[str, str] | None = None,
        required_columns: tuple[str, ...] = (),
        start_date: str | pd.Timestamp | None = None,
        end_date: str | pd.Timestamp | None = None,
        available_from: dict[str, Any] | None = None,
    ) -> dict[str, pd.Timestamp]:
        """Return latest valid stored date per symbol for the requested interval."""

        spec = self.catalog.spec(dataset)
        if spec.date_column is None:
            return {}
        date_column = spec.date_column
        result: dict[str, pd.Timestamp] = {}
        files = self.catalog.files(dataset)
        required = set(required_columns)
        invalid_symbols: set[str] = set()
        first_dates: dict[str, pd.Timestamp] = {}
        lower = pd.Timestamp(start_date).normalize() if start_date is not None else None
        upper = pd.Timestamp(end_date).normalize() if end_date is not None else None
        listed = {
            str(symbol).strip().upper(): pd.Timestamp(value).normalize()
            for symbol, value in dict(available_from or {}).items()
            if value is not None and not pd.isna(value)
        }
        for path in files:
            schema = set(pq.ParquetFile(path).schema.names)
            columns = [date_column, "symbol", *(column for column in required if column in schema)]
            if dimension is not None:
                columns.append(dimension[0])
            try:
                frame = pd.read_parquet(path, columns=list(dict.fromkeys(columns)))
            except (KeyError, ValueError):
                continue
            frame[date_column] = pd.to_datetime(frame[date_column], errors="coerce")
            if lower is not None:
                frame = frame.loc[frame[date_column].ge(lower)]
            if upper is not None:
                frame = frame.loc[frame[date_column].le(upper)]
            if dimension is not None:
                name, value = dimension
                if name not in frame:
                    continue
                frame = frame.loc[frame[name].astype(str).eq(str(value))]
            if frame.empty or "symbol" not in frame:
                continue
            normalized_symbols = frame["symbol"].astype(str).str.upper()
            if required:
                if not required.issubset(schema):
                    invalid_symbols.update(normalized_symbols)
                    continue
                invalid = frame[list(required)].isna().any(axis=1)
                invalid_symbols.update(normalized_symbols.loc[invalid])
                frame = frame.loc[~invalid]
            for symbol, earliest in (
                frame.dropna(subset=[date_column, "symbol"])
                .groupby("symbol")[date_column]
                .min()
                .items()
            ):
                key = str(symbol).upper()
                timestamp = pd.Timestamp(earliest).normalize()
                if key not in first_dates or timestamp < first_dates[key]:
                    first_dates[key] = timestamp
            for symbol, latest in (
                frame.dropna(subset=[date_column, "symbol"])
                .groupby("symbol")[date_column]
                .max()
                .items()
            ):
                key = str(symbol).upper()
                timestamp = pd.Timestamp(latest).normalize()
                if key not in result or timestamp > result[key]:
                    result[key] = timestamp
        for symbol in invalid_symbols:
            result.pop(symbol, None)
        if lower is not None:
            # Trading calendars and initial suspensions can delay the first row,
            # but a missing full month means the requested history is incomplete.
            tolerance = pd.Timedelta(31, unit="D")
            for symbol in list(result):
                expected = max(lower, listed.get(symbol, lower))
                if first_dates.get(symbol, expected) > expected + tolerance:
                    result.pop(symbol, None)
        return result

    def dimension_watermarks(self, dataset: str, dimension: str) -> dict[str, pd.Timestamp]:
        """Return latest stored date per field/index dimension."""

        spec = self.catalog.spec(dataset)
        if spec.date_column is None:
            return {}
        result: dict[str, pd.Timestamp] = {}
        for path in self.catalog.files(dataset):
            try:
                frame = pd.read_parquet(path, columns=[spec.date_column, dimension])
            except (KeyError, ValueError):
                continue
            frame[spec.date_column] = pd.to_datetime(frame[spec.date_column], errors="coerce")
            for value, latest in (
                frame.dropna(subset=[spec.date_column, dimension])
                .groupby(dimension)[spec.date_column]
                .max()
                .items()
            ):
                key = str(value)
                timestamp = pd.Timestamp(latest).normalize()
                if key not in result or timestamp > result[key]:
                    result[key] = timestamp
        return result

    def _reconcile_partition_inventory(
        self,
        dataset: str,
        files: list[Path],
    ) -> dict[str, Any]:
        spec = self.catalog.spec(dataset)
        entries: list[tuple[Path, int, str | None, str | None]] = []
        for path in files:
            frame = (
                pd.read_parquet(path, columns=[spec.date_column])
                if spec.date_column is not None
                else pd.DataFrame()
            )
            rows = int(pq.ParquetFile(path).metadata.num_rows)
            min_date, max_date = self._date_range(frame, spec.date_column)
            entries.append((path, rows, min_date, max_date))
        return self.operations.reconcile_partitions(dataset, entries)

    def _partitions(self, dataset: str, frame: pd.DataFrame) -> list[tuple[Path, pd.DataFrame]]:
        value = frame.copy()
        base = self.catalog.path(dataset)
        if dataset == "rq.instruments":
            value["snapshot_date"] = pd.to_datetime(value["snapshot_date"]).dt.normalize()
            return [
                (
                    base / f"snapshot_date={date:%Y-%m-%d}" / "part.parquet",
                    part,
                )
                for date, part in value.groupby("snapshot_date", sort=True)
            ]
        if dataset in {"rq.bars", "rq.paused", "rq.is_st", "rq.daily_factors"}:
            value["date"] = pd.to_datetime(value["date"]).dt.normalize()
            return [
                (
                    base / f"year={int(year):04d}" / f"month={int(month):02d}" / "part.parquet",
                    part,
                )
                for (year, month), part in value.groupby(
                    [value["date"].dt.year, value["date"].dt.month],
                    sort=True,
                )
            ]
        if dataset == "rq.index_components":
            value["date"] = pd.to_datetime(value["date"]).dt.normalize()
            return [
                (
                    base / f"year={int(year):04d}" / "part.parquet",
                    part,
                )
                for year, part in value.groupby(value["date"].dt.year, sort=True)
            ]
        if dataset.startswith("rq.financials."):
            value["quarter"] = value["quarter"].astype(str).str.lower()
            return [
                (
                    base / f"report_year={year}" / "part.parquet",
                    part,
                )
                for year, part in value.groupby(value["quarter"].str[:4], sort=True)
            ]
        if dataset == "canonical.fundamentals":
            value["available_date"] = pd.to_datetime(value["available_date"]).dt.normalize()
            return [
                (
                    base / f"year={int(year):04d}" / "part.parquet",
                    part,
                )
                for year, part in value.groupby(value["available_date"].dt.year, sort=True)
            ]
        if dataset == "runtime.factor_returns":
            value["date"] = pd.to_datetime(value["date"]).dt.normalize()
            return [
                (
                    base / f"year={int(year):04d}" / "part.parquet",
                    part,
                )
                for year, part in value.groupby(value["date"].dt.year, sort=True)
            ]
        raise KeyError(f"Dataset does not have a partition policy: {dataset}")

    @staticmethod
    def _date_range(frame: pd.DataFrame, column: str | None) -> tuple[str | None, str | None]:
        if not column or column not in frame:
            return None, None
        values = pd.to_datetime(frame[column], errors="coerce").dropna()
        if values.empty:
            return None, None
        return values.min().strftime("%Y-%m-%d"), values.max().strftime("%Y-%m-%d")


__all__ = ["OperationsStore", "RuntimeStore"]
