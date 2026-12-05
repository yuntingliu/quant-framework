"""Check the evaluator against borrowed Issue #7/#8 file contracts.

This optional command never downloads data and never contacts a provider. Point
``--suite-root`` at a checkout of the Issue #7 task PR and pass exported Issue
#8 neutral records to verify the interfaces without vendoring either tree.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from apps.api.services.comparison.evaluation_protocol import (
    freeze_protocol,
    read_json,
)
from apps.api.services.comparison.external_contract import (
    contract_plan,
    validate_trial_record_shape,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _records(paths: list[Path]) -> list[Any]:
    loaded = []
    for path in paths:
        value = read_json(path)
        loaded.extend(value if isinstance(value, list) else [value])
    return loaded


def _parameters() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--suite-root", type=Path, required=True)
    cli.add_argument("--records", nargs="*", type=Path, default=[])
    cli.add_argument("--out", type=Path)
    return cli


def main(argv: list[str] | None = None) -> int:
    args = _parameters().parse_args(argv)
    try:
        root = args.suite_root.resolve()
        manifest = read_json(root / "benchmark" / "manifest.json")
        plan = contract_plan(manifest)
        lock, tasks = freeze_protocol(plan, root)
        suite = {
            "task_set": lock["task_set"],
            "task_set_version": lock["task_set_version"],
            "dev_tasks": len(tasks),
            "categories": sorted({frozen.task["category"] for frozen in tasks.values()}),
            "outcomes": sorted({frozen.task["expected_outcome"] for frozen in tasks.values()}),
            "protocol_sha256": lock["protocol_sha256"],
        }
        records = _records(args.records)
        checked = [validate_trial_record_shape(record) for record in records]
        result = {
            "suite": suite,
            "records": {
                "count": len(checked),
                "tasks": sorted({row["task_id"] for row in checked}),
                "statuses": sorted({row["status"] for row in checked}),
            },
        }
        if args.out is not None:
            _write_json(args.out, result)
        print(
            f"External contract compatible: {suite['task_set']} "
            f"({suite['dev_tasks']} dev tasks), {len(checked)} Issue #8 records"
        )
        return 0
    except (OSError, TypeError, KeyError, ValueError) as exc:
        print(f"External compatibility error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
