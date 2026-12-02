"""Read frozen snapshot references from the application database without migrating it."""

import sqlite3
from contextlib import closing

# Table names and expressions are fixed here. Only the manifest ID is a query parameter.
_INDEXES = {
    "backtests": ("backtests", "coalesce(provenance_json, '{}')", "id", "json_extract(doc, '$.data_manifest_id') = :id"),
    "jobs": ("backtest_jobs", "request_json", "id, status", "json_extract(doc, '$.data_manifest_id') = :id"),
    "experiments": (
        "research_experiments", "protocol_json",
        "id, coalesce(json_extract(doc, '$.data_snapshot_status'), 'unverified') AS data_snapshot_status",
        "json_extract(doc, '$.data_manifest_id') = :id",
    ),
    "reports": (
        "report_reference_reservations", "reference_json", "report_id, status",
        """(json_extract(doc, '$.kind') = 'data_manifest' AND json_extract(doc, '$.id') = :id)
        OR (json_extract(doc, '$.kind') = 'backtest' AND json_extract(doc, '$.details.data_manifest.id') = :id)""",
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
            for name, (table, payload, fields, match) in _INDEXES.items():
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
                        FROM records WHERE json_type(doc) IS NOT 'object' OR ({match}) ORDER BY 1, 2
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
