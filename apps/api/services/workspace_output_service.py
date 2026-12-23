"""Validate the canonical Harness outputs and derive their display content."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from apps.api.services import report_reference_service

_DRAFT_MARKER = "<!-- alphalab-report-draft -->"
_REPORT_RECEIPT = re.compile(r"\n?<!-- alphalab-report-v1 ([a-f0-9]{64}) -->\s*\Z")
_REPORT_DESCRIPTION = "AlphaLab quantitative report"
_OUTPUT_SCHEMA = Path(__file__).resolve().parents[3] / "integrations/conexus/alphalab-research-agent/workspace-output.schema.json"
_OUTPUT_NODES = {
    "decisionNotebook": "alphalab-decision-notebook-v1",
    "workspaceResult": "alphalab-workspace-result-v1",
    "workspaceCommands": "alphalab-workspace-commands-v1",
}
_WIDGETS = {f"{mode}.workbench" for mode in ("project", "data", "factor", "strategy", "validation", "report")}


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    schema = json.loads(_OUTPUT_SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def prepare_workspace_outputs(
    request_id: str,
    outputs: dict[str, Any],
    *,
    reserve_references: bool = True,
) -> dict[str, Any]:
    """Return a complete atomic edit batch, or a bounded error the Agent can correct."""

    try:
        encoded = json.dumps(outputs, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return _invalid(["outputs must contain only finite JSON values"])
    if len(encoded) > 600_000:
        return _invalid(["outputs exceeds the 600000-character limit"])
    errors = sorted(_validator().iter_errors(outputs), key=lambda error: str(error.json_path))
    if errors:
        # Do not echo rejected content: it may contain source, secrets, or unrelated old reports.
        return _invalid([
            f"{'.'.join(map(str, error.absolute_path)) or 'outputs'}: invalid {error.validator}; follow the canonical output schema"
            for error in errors[:10]
        ])
    result = outputs["workspaceResult"]
    batch = outputs["workspaceCommands"]
    reference_validation = None
    if result["requestId"] != request_id or batch["requestId"] != request_id:
        return _invalid(["workspaceResult and workspaceCommands must use the current request_id"])
    semantic_errors = []
    if result["kind"] == "document":
        has_columns, has_rows = "columns" in result, "rows" in result
        if has_columns != has_rows:
            semantic_errors.append("A result table requires both columns and rows")
        elif has_columns:
            keys = [column["key"] for column in result["columns"]]
            if len(keys) != len(set(keys)):
                semantic_errors.append("Result table column keys must be unique")
            if any(set(row) != set(keys) for row in result["rows"]):
                semantic_errors.append("Every result row must contain exactly the declared column keys")
            if keys == ["field", "value"] and any(
                not isinstance(row.get("field"), str) or not row["field"].strip()
                for row in result["rows"]
            ):
                semantic_errors.append("A field/value table requires nonempty string field names")
    commands = batch["commands"]
    focus_indexes = [index for index, command in enumerate(commands) if command["type"] == "set_focus"]
    for index, command in enumerate(commands):
        kind = command["type"]
        if kind == "open_result" and (
            result["kind"] != "document" or command["resultId"] != result["reportId"]
        ):
            semantic_errors.append("open_result must reference the current workspaceResult.reportId")
        if kind in {"open_widget", "close_widget"} and command["widgetId"] not in _WIDGETS:
            semantic_errors.append("widgetId must be a declared AlphaLab workbench")
        if kind in {"switch_mode", "open_widget", "open_result"} and any(position > index for position in focus_indexes):
            semantic_errors.append("set_focus must precede mode and open commands")
        if kind == "set_focus" and not any(key in command for key in ("projectId", "strategyId", "backtestId", "symbol", "date")):
            semantic_errors.append("set_focus requires a project, backtest, symbol, or date")
    if semantic_errors:
        return _invalid(list(dict.fromkeys(semantic_errors)))
    if result["kind"] == "document" and (result.get("references") or ("references" in result and result.get("projectId"))):
        project_id = result.get("projectId")
        if not project_id:
            return _invalid(["projectId is required when a report contains evidence references"])
        try:
            if reserve_references:
                reference_validation = report_reference_service.store().reserve(
                    result["reportId"], request_id, project_id, result["references"], report=result
                )
            else:
                reference_validation = report_reference_service.store().validate(
                    project_id, result["references"]
                )
        except (KeyError, ValueError) as exc:
            return _invalid([str(exc)])
    content = {
        "decisionNotebook": outputs["decisionNotebook"]["baseCase"][:600],
        "workspaceResult": f"研究报告：{result['title']}" if result["kind"] == "document" else "本轮未交付研究报告。",
        "workspaceCommands": "工作台请求：" + " → ".join(command["type"] for command in commands) if commands else "本轮无工作台导航请求。",
    }
    operations = [
        {"kind": "patch", "node_id": node_id, "set": {"content": content[key], "data": outputs[key]}}
        for key, node_id in _OUTPUT_NODES.items()
    ]
    if reference_validation and reserve_references:
        receipt = reference_validation["receipt"]
        operations.append({
            "kind": "patch", "node_id": result["reportId"],
            "set": {
                "description": _REPORT_DESCRIPTION,
                "contentPatch": {"operation": "replace", "find": _DRAFT_MARKER,
                                 "replace": f"<!-- alphalab-report-v1 {receipt} -->"},
            },
        })
    return {
        "status": "succeeded",
        "request_id": request_id,
        "summary": outputs["summary"],
        "reference_validation": reference_validation,
        "operations": operations,
    }


def _invalid(errors: list[str]) -> dict[str, Any]:
    return {
        "status": "failed",
        "error_code": "INVALID_WORKSPACE_OUTPUTS",
        "error_summary": "Workspace outputs were rejected. Correct the fields and prepare again before editing output nodes.",
        "errors": errors[:10],
    }


def validate_workspace_delivery(workspace: dict[str, Any]) -> dict[str, Any]:
    """Gate browser delivery even when an Agent bypasses output preparation."""

    nodes = {node["id"]: node for node in workspace.get("nodes", [])}
    for node in nodes.values():
        if node.get("type") not in {"note", "document"} or node.get("description") != _REPORT_DESCRIPTION:
            continue
        values = node.get("values", {})
        markdown = values.get("content")
        match = _REPORT_RECEIPT.search(markdown) if isinstance(markdown, str) else None
        if match:
            metadata = report_reference_service.store().published_metadata(node["id"], match[1])
            if metadata:
                values["data"] = {**(values.get("data") or {}), **metadata}
                values["content"] = markdown[:match.start()]
    if not all(node_id in nodes for node_id in _OUTPUT_NODES.values()):
        return workspace
    outputs = {key: nodes[node_id].get("values", {}).get("data") for key, node_id in _OUTPUT_NODES.items()}
    batch = outputs["workspaceCommands"]
    if isinstance(batch, dict) and batch.get("requestId") == "" and batch.get("commands") == []:
        return workspace  # Unused template outputs have no current request to deliver.
    outputs["summary"] = "Workspace delivery"
    request_id = batch.get("requestId", "") if isinstance(batch, dict) else ""
    prepared = prepare_workspace_outputs(request_id, outputs, reserve_references=False)
    output_runs = {nodes[node_id].get("updatedByRunId") for node_id in _OUTPUT_NODES.values()}
    if len(output_runs) != 1 or not all(output_runs):
        prepared = _invalid(["The three Harness outputs must be committed by the same run"])
    result = outputs["workspaceResult"]
    if prepared["status"] == "succeeded" and result["kind"] == "document":
        report = nodes.get(result["reportId"])
        if not report or report.get("type") not in {"note", "document"} or report.get("description") != "AlphaLab quantitative report" or not report.get("values", {}).get("content"):
            prepared = _invalid(["workspaceResult must reference an existing AlphaLab report Document"])
        elif (report.get("values", {}).get("data") or {}).get("requestId", request_id) != request_id:
            prepared = _invalid(["A published report belongs to its original request; create a new report draft"])
        elif prepared.get("reference_validation") and "provenance" not in (report.get("values", {}).get("data") or {}):
            values = report.get("values", {})
            data = dict(values.get("data") or {})
            provenance = dict(data.get("provenance") or {})
            provenance["projectId"] = prepared["reference_validation"]["project_id"]
            provenance["references"] = prepared["reference_validation"]["references"]
            data["provenance"] = provenance
            values["data"] = data
            report["values"] = values
    workspace["outputValidation"] = {key: value for key, value in prepared.items() if key in {"status", "error_code", "error_summary", "errors"}}
    if prepared["status"] == "failed":
        nodes[_OUTPUT_NODES["workspaceCommands"]]["values"]["data"] = {
            "version": 1, "requestId": request_id, "deliveryError": prepared["error_summary"],
        }
    else:
        for operation in prepared["operations"]:
            if "content" in operation["set"]:
                nodes[operation["node_id"]]["values"]["content"] = operation["set"]["content"]
    return workspace
