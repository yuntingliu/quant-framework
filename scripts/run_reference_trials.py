"""Generate neutral trial records from scripted Issue #9 reference scenarios."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from apps.api.services.comparison.evaluation_protocol import read_json
from apps.api.services.comparison.reference_runner import build_trials


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _parameters() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--suite-root", type=Path, required=True)
    cli.add_argument("--plan", type=Path, required=True)
    cli.add_argument("--scenario", type=Path, required=True)
    cli.add_argument("--records-out", type=Path, required=True)
    cli.add_argument("--observations-out", type=Path, required=True)
    return cli


def main(argv: list[str] | None = None) -> int:
    args = _parameters().parse_args(argv)
    try:
        records, observations = build_trials(
            read_json(args.plan), args.suite_root, read_json(args.scenario)
        )
        _write_json(args.records_out, records)
        _write_json(args.observations_out, observations)
        print(f"Wrote {len(records)} neutral records and observation sidecars")
        return 0
    except (OSError, TypeError, KeyError, ValueError) as exc:
        print(f"Reference trial generation error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
