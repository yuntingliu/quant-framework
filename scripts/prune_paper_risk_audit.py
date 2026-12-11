"""Prune the paper-risk audit; a dry run unless ``--apply`` is given.

The audit grows with every preview refresh, and nothing pruned it. This command
is deliberately conservative:

* it never deletes an evaluation that an order points to — that is the record of
  why a fill happened, not a log line;
* a snapshot still named by a surviving evaluation stays;
* preview claims are kept: they are the double-execution guard, not an audit log;
* without ``--apply`` it only reports what would be deleted.

    python scripts/prune_paper_risk_audit.py --older-than-days 180
    python scripts/prune_paper_risk_audit.py --older-than-days 180 --apply
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from alphalab import ResultStore  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--older-than-days",
        type=int,
        default=180,
        help="delete audit rows older than this many days (default: 180)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="actually delete; without this flag the command only reports",
    )
    parser.add_argument(
        "--database",
        default=None,
        help="database file to prune (default: the configured runtime database)",
    )
    args = parser.parse_args(argv)
    if args.older_than_days < 1:
        parser.error("--older-than-days must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.older_than_days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    store = ResultStore(Path(args.database) if args.database else None)
    try:
        counts = store.risk_audit_counts(cutoff)
        print(f"Paper-risk audit older than {cutoff} ({args.older_than_days} days)")
        for name in ("risk_evaluations", "risk_snapshots", "risk_analyses", "risk_preview_claims"):
            print(f"  {name:24} {counts[name]:6}")
        print(
            f"  {'protected evaluations':24} {counts['protected_evaluations']:6}"
            "  (named by an order; never deleted)"
        )
        if not args.apply:
            print("\nDry run: nothing was deleted. Re-run with --apply to delete.")
            return 0
        deleted = store.prune_risk_audit(cutoff)
        print(
            "\nDeleted: "
            f"{deleted['risk_evaluations']} evaluations, "
            f"{deleted['risk_snapshots']} snapshots, "
            f"{deleted['risk_analyses']} analyses."
        )
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
