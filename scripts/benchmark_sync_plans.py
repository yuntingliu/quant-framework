"""Time the offline enqueue path on a fresh local SQLite runtime."""

import json
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alphalab.dataio.runtime import OperationsStore
from alphalab.dataio.sync_plans import enqueue


def main():
    with tempfile.TemporaryDirectory() as root:
        ops = OperationsStore(root)
        durations = []
        job_ids = set()
        for _ in range(200):
            start = time.perf_counter_ns()
            with ops._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                job_ids.add(
                    enqueue(
                        db,
                        {
                            "source": "rq",
                            "datasets": ["bars"],
                            "symbols": ["000001.SZ"],
                            "start": "2025-01-02",
                            "end": "2025-01-02",
                        },
                    )
                )
            durations.append((time.perf_counter_ns() - start) / 1e6)
        assert len(job_ids) == len(ops.list_jobs()) == 1
        print(
            json.dumps(
                {
                    "platform": platform.system(),
                    "python": platform.python_version(),
                    "triggers": len(durations),
                    "jobs": len(job_ids),
                    "first_insert_ms": round(durations[0], 3),
                    "duplicate_median_ms": round(statistics.median(durations[1:]), 3),
                    "duplicate_p95_ms": round(sorted(durations[1:])[189], 3),
                }
            )
        )


if __name__ == "__main__":
    main()
