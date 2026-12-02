"""Data dependencies observed while reading one verified snapshot view."""

import json
from pathlib import Path

import pandas as pd

from alphalab.dataio.errors import DataLoadError


class SnapshotReadTrace:
    def __init__(self, root: Path, manifest: dict):
        self._root = root
        self._manifest_id = manifest["id"]
        self._files = {entry["path"]: entry for entry in manifest["files"]}
        self._partitions: set[str] = set()
        self._coverage: set[str] = set()
        self._queries: dict[str, dict] = {}

    def partition(self, path: Path, *, coverage: bool = False) -> None:
        relative = path.relative_to(self._root).as_posix()
        if relative not in self._files:
            raise DataLoadError(f"Partition is not in the verified snapshot manifest: {relative}")
        (self._coverage if coverage else self._partitions).add(relative)

    def query(self, operation, frame=None, date_column=None, **bounds):
        query = {"operation": operation, **{k: str(v) for k, v in bounds.items() if v is not None}}
        if date_column is not None:
            dates = frame.index if date_column == "index" else frame.get(date_column)
            query["returned_range"] = None
            if dates is not None and len(dates):
                first, last = dates.min(), dates.max()
                if pd.notna(first) and pd.notna(last):
                    query["returned_range"] = {
                        "column": date_column,
                        "start": pd.Timestamp(first).date().isoformat(),
                        "end": pd.Timestamp(last).date().isoformat(),
                    }
        self._queries[json.dumps(query, sort_keys=True)] = query

    def to_dict(self):
        def entries(paths):
            return [
                {key: self._files[path][key] for key in ("dataset", "path", "sha256", "bytes")}
                for path in sorted(paths)
            ]

        return {
            "version": 1,
            "data_manifest_id": self._manifest_id,
            "partitions": entries(self._partitions),
            "coverage_partitions": entries(self._coverage),
            "queries": [self._queries[key] for key in sorted(self._queries)],
        }
