"""Check the evaluator against borrowed Issue #7/#8 file contracts.

This optional command never downloads data and never contacts a provider. Point
``--suite-root`` at a checkout of the Issue #7 task PR and pass exported Issue
#8 neutral records to verify their basic identity against the frozen suite.
Use --shape-only for stub exports whose IDs/categories do not match Issue #7.
Neither mode attests experiment controls or grades actual evidence.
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
    validate_trial_record_identity,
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
    cli.add_argument(
        "--shape-only", action="store_true",
        help="Check exported record structure without requiring task identity or runtime compatibility.",
    )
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
        checked = []
        trial_ids = set()
        for record in records:
            row = (
                validate_trial_record_shape(record) if args.shape_only
                else validate_trial_record_identity(record, tasks)
            )
            if not args.shape_only and row["trial_id"] in trial_ids:
                raise ValueError("Duplicate neutral trial record")
            trial_ids.add(row["trial_id"])
            checked.append(row)
        mode = "shape_only" if args.shape_only else "suite_identity"
        result = {
            "suite": suite,
            "records": {
                "count": len(checked),
                "check_mode": mode,
                "status": "checked" if checked else "not_checked",
                "tasks": sorted({row["task_id"] for row in checked}),
                "statuses": sorted({row["status"] for row in checked}),
            },
            "scope": "No grading or experiment-control attestation was performed.",
        }
        if args.out is not None:
            _write_json(args.out, result)
        print(f"External suite validated: {suite['task_set']} ({suite['dev_tasks']} dev tasks)")
        if not checked:
            print("No Issue #8 records supplied; record compatibility was not checked.")
        elif args.shape_only:
            print(f"Shape-only check passed: {len(checked)} records; scoring compatibility was not checked.")
        else:
            print(f"Suite identity and runtime metadata check passed: {len(checked)} records.")
        print(result["scope"])
        return 0
    except (OSError, TypeError, KeyError, ValueError) as exc:
        print(f"External compatibility error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
