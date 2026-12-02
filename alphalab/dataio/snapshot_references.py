"""Read frozen snapshot references from the application database without migrating it."""

import sqlite3
from contextlib import closing

from alphalab.dataio.errors import DataLoadError

# Table names, selected fields and the expression identifying a snapshot are fixed.
_INDEXES = {
    "backtests": (
        "backtests", "coalesce(provenance_json, '{}')", "id",
        """coalesce(json_extract(doc, '$.data_manifest_id'),
                    CASE WHEN json_extract(doc, '$.data.kind') = 'data_snapshot' THEN '' END)""",
    ),
    "jobs": ("backtest_jobs", "request_json", "id, status", "json_extract(doc, '$.data_manifest_id')"),
    "experiments": (
        "research_experiments", "protocol_json",
        "id, coalesce(json_extract(doc, '$.data_snapshot_status'), 'unverified') AS data_snapshot_status",
        "json_extract(doc, '$.data_manifest_id')",
    ),
    "reports": (
        "report_reference_reservations", "reference_json", "report_id, status",
        """CASE json_extract(doc, '$.kind')
        WHEN 'data_manifest' THEN coalesce(json_extract(doc, '$.id'), '')
        WHEN 'backtest' THEN json_extract(doc, '$.details.data_manifest.id') END""",
    ),
}


def read_snapshot_references(path, identity):
    """Return known matches and the read status of each source in one SQLite snapshot."""
    rows = {name: [] for name in _INDEXES}
    statuses = dict.fromkeys(_INDEXES, "not_initialized")
    if not path.exists():
        return rows, statuses
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name, (table, payload, fields, snapshot_id) in _INDEXES.items():
                if table not in tables:
                    continue
                statuses[name] = "available"
                try:
                    # Malformed rows flag incomplete coverage while valid matches remain visible.
                    query = f"""
                        WITH records AS (
                            SELECT *, CASE WHEN json_valid({payload}) THEN {payload} END AS doc FROM {table}
                        )
                        SELECT DISTINCT {fields}, json_type(doc) IS NOT 'object' AS invalid
                        FROM records WHERE json_type(doc) IS NOT 'object' OR ({snapshot_id}) = :id ORDER BY 1, 2
                    """
                    for row in connection.execute(query, {"id": identity}):
                        item = dict(row)
                        if item.pop("invalid"):
                            statuses[name] = "unreadable"
                        else:
                            rows[name].append(item)
                except sqlite3.DatabaseError:
                    statuses[name] = "unreadable"
    except sqlite3.DatabaseError:
        statuses = dict.fromkeys(_INDEXES, "unreadable")
    return rows, statuses


def stored_snapshot_ids(connection):
    """Yield (source, snapshot ID) for the known offline application indexes."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for name, (table, payload, _, snapshot_id) in _INDEXES.items():
        if table not in tables:
            continue
        if name == "backtests" and "provenance_json" not in {
            row[1] for row in connection.execute("PRAGMA table_info(backtests)")
        }:
            yield from ((name, None) for _ in connection.execute("SELECT 1 FROM backtests"))
            continue
        query = f"WITH records AS (SELECT {payload} AS doc FROM {table}) SELECT json_type(doc), {snapshot_id} FROM records"
        for kind, identity in connection.execute(query):
            if kind != "object":
                raise ValueError(f"Invalid reference record in {table}")
            yield name, identity


def check_gc_references(runtime_root, manifests):
    for relative in ("app/alphalab.db", "snapshots/references.sqlite3"):
        path = runtime_root / relative
        if path.is_symlink():
            raise DataLoadError(f"Unexpected reference database: {relative}")
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                refs = (stored_snapshot_ids(db) if relative == "app/alphalab.db" else
                        db.execute("SELECT 'registered reports', snapshot_id FROM report_references"))
                for source, identity in refs:
                    if identity is not None and identity not in manifests:
                        raise DataLoadError(f"Missing manifest referenced by {source}; cleanup aborted")
        except (sqlite3.DatabaseError, ValueError) as exc:
            raise DataLoadError(f"Unreadable snapshot references in {relative}; cleanup aborted") from exc
