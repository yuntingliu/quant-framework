"""Command-line entry point for local AlphaLab data operations."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

from alphalab.dataio.catalog import DataCatalog
from alphalab.dataio.errors import DataLoadError
from alphalab.dataio.quality import validate_all, validate_dataset
from alphalab.dataio.readiness import ResearchScope, evaluate
from alphalab.dataio.repair import execute_repair, plan_repair
from alphalab.dataio.rq_templates import (
    DEFAULT_RQ_SYNC_TEMPLATE_ID,
    list_rq_sync_templates,
)
from alphalab.dataio.runtime import OperationsStore, RuntimeStore
from alphalab.dataio.sync import SyncJobManager, SyncRequest, build_sync_plan


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="alphalab")
    commands = parser.add_subparsers(dest="command", required=True)
    data = commands.add_parser("data", help="Manage local runtime data")
    data_commands = data.add_subparsers(dest="data_command", required=True)
    data_commands.add_parser("catalog", help="List runtime datasets")
    data_commands.add_parser("status", help="Show runtime readiness")
    data_commands.add_parser("templates", help="List built-in RQ sync templates")

    plan = data_commands.add_parser("plan", help="Preview an RQ sync")
    _add_sync_arguments(plan)
    sync = data_commands.add_parser("sync", help="Run an RQ sync")
    _add_sync_arguments(sync)

    validate = data_commands.add_parser("validate", help="Validate runtime datasets")
    validate.add_argument("dataset", nargs="?", help="Dataset id; omit to validate all")
    validate.add_argument("--datasets", help="Comma-separated dataset ids")
    validate.add_argument("--start", help="Required coverage start date")
    validate.add_argument("--as-of", help="Required coverage end date")
    validate.add_argument("--fail-on-gap", action="store_true")
    jobs = data_commands.add_parser("jobs", help="List local sync jobs")
    jobs.add_argument("--limit", type=int, default=20)

    readiness = data_commands.add_parser(
        "readiness", help="Evaluate a research scope against stored data"
    )
    readiness.add_argument("--project", required=True)
    readiness.add_argument("--symbols", required=True, help="Comma-separated symbol list")
    readiness.add_argument("--start", required=True)
    readiness.add_argument("--end", required=True)
    readiness.add_argument("--as-of", dest="as_of")
    readiness.add_argument(
        "--field",
        action="append",
        default=[],
        help="dataset:field[,field]; repeat for multiple datasets",
    )
    readiness.add_argument("--index", action="append", default=[], help="Index membership id")
    readiness.add_argument("--require-trading", action="store_true")
    readiness.add_argument("--max-rows", type=int, default=2_000_000)
    readiness.add_argument("--no-store", action="store_true", help="Do not persist the report")

    repair = data_commands.add_parser(
        "repair", help="Run the minimal repair for a stored readiness report"
    )
    repair.add_argument("report_id")
    repair.add_argument("--confirm", action="store_true", help="Required to submit sync jobs")
    repair.add_argument("--timeout", type=float, default=600.0)
    repair.add_argument("--batch-index", type=int, help="Select one zero-based repair batch")
    repair.add_argument(
        "--include-warnings",
        action="store_true",
        help="Also repair warning findings, not only blocked gaps",
    )
    dev = commands.add_parser("dev", help="Inspect the local development runtime")
    dev_commands = dev.add_subparsers(dest="dev_command", required=True)
    dev_commands.add_parser("doctor", help="Report local runtime readiness")
    serve = dev_commands.add_parser("serve", help="Serve the built workbench and API locally")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--agent", choices=["local", "remote", "off"], default="local")
    serve.add_argument("--agent-port", type=int, default=0, help="Local Conexus port; 0 selects an available port")
    return parser


def _add_sync_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("source", choices=["rq"])
    parser.add_argument(
        "--template",
        default=DEFAULT_RQ_SYNC_TEMPLATE_ID,
        choices=[item.id for item in list_rq_sync_templates()],
        help="Acquisition template; datasets default to the template contract",
    )
    parser.add_argument(
        "--datasets",
        default=None,
        help="Comma-separated: instruments,bars,fundamentals,factors",
    )
    parser.add_argument(
        "--symbols",
        help="Comma-separated framework symbols; omit to resolve the full template scope",
    )
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--force", action="store_true")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "dev" and args.dev_command == "serve":
        from alphalab.devtools import serve_workbench

        try:
            serve_workbench(host=args.host, port=args.port, agent=args.agent, agent_port=args.agent_port)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    if args.command == "dev" and args.dev_command == "doctor":
        from alphalab.devtools import doctor_report

        result = doctor_report()
        print(json.dumps(result, indent=2, ensure_ascii=True, default=str))
        return 0 if result.get("status") == "ready" else 1
    if args.command != "data":
        return 2
    result: Any
    if args.data_command == "catalog":
        result = DataCatalog().list()
    elif args.data_command == "status":
        result = DataCatalog().summary()
    elif args.data_command == "templates":
        result = [item.to_dict() for item in list_rq_sync_templates()]
    elif args.data_command == "jobs":
        result = OperationsStore().list_jobs(limit=max(1, args.limit))
    elif args.data_command == "validate":
        selected = _split(args.datasets) if args.datasets else None
        if args.dataset and selected:
            raise SystemExit("dataset and --datasets cannot be used together")
        result = (
            validate_dataset(
                args.dataset,
                start_date=args.start,
                as_of_date=args.as_of,
                fail_on_gap=args.fail_on_gap,
            )
            if args.dataset
            else validate_all(
                datasets=selected,
                start_date=args.start,
                as_of_date=args.as_of,
                fail_on_gap=args.fail_on_gap,
            )
        )
    elif args.data_command == "readiness":
        scope = ResearchScope(
            project_id=args.project,
            symbols=tuple(_split(args.symbols)),
            start=args.start,
            end=args.end,
            as_of=args.as_of,
            fields=_parse_fields(args.field),
            indexes=tuple(args.index),
            max_rows=args.max_rows,
            require_trading=args.require_trading,
        )
        store = RuntimeStore()
        report = evaluate(scope, store=store)
        result = report.to_dict()
        if not args.no_store:
            result["report_id"] = store.operations.record_readiness(result)
    elif args.data_command == "repair":
        if not args.confirm:
            raise SystemExit("Running a data repair requires --confirm")
        store = RuntimeStore()
        payload = store.operations.get_readiness(args.report_id)
        if payload is None:
            raise SystemExit(f"Readiness report not found: {args.report_id}")
        plan = plan_repair(payload, include_warnings=args.include_warnings)
        if plan.batches or args.batch_index is not None:
            try:
                plan = plan.for_batch(args.batch_index)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        try:
            with store.operations.repair_owner(args.report_id, plan.to_dict()) as repair_id:
                outcome = execute_repair(
                    plan,
                    store=store,
                    timeout_seconds=max(1.0, args.timeout),
                )
                store.operations.update_repair(
                    repair_id,
                    status=outcome.status,
                    result=outcome.to_dict(),
                    finished=True,
                )
        except DataLoadError as exc:
            raise SystemExit(str(exc)) from exc
        result = {"id": repair_id, **outcome.to_dict()}
    elif args.data_command in {"plan", "sync"}:
        request = SyncRequest(
            source=args.source,
            template_id=args.template,
            datasets=_split(args.datasets) if args.datasets else None,
            symbols=_split(args.symbols) if args.symbols else None,
            start=args.start,
            end=args.end,
            force=args.force,
        )
        if args.data_command == "plan":
            result = build_sync_plan(request)
        else:
            result = SyncJobManager().run_now(request)
    else:
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=True, default=str))
    if args.data_command in {"repair", "sync"}:
        return 0 if result.get("status") in {"succeeded", "nothing_to_repair"} else 1
    if isinstance(result, dict) and result.get("status") in {"failed", "invalid", "blocked"}:
        return 1
    if isinstance(result, list) and any(
        isinstance(item, dict) and item.get("status") in {"failed", "invalid"}
        for item in result
    ):
        return 1
    return 0


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_fields(values: list[str]) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    for value in values:
        dataset, separator, names = value.partition(":")
        if not separator or not dataset.strip():
            raise SystemExit(f"Expected dataset:field[,field], received {value!r}")
        fields.setdefault(dataset.strip(), []).extend(_split(names))
    return fields


if __name__ == "__main__":
    raise SystemExit(main())
