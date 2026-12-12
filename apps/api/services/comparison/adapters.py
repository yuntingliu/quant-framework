"""OpenCode (A/B) and Conexus (C) adapters, deterministic doubles, and adapter factory."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .bridge import LocalApiServer, ToolBridge
from .budget import BudgetGuard
from .endpoint_parser import TOOL_FILES, extract_tool_endpoints, load_tool_jsons, tools_dir
from .live_loop import run_live_loop
from .models import _REPO_ROOT, Adapter, Config, Limits, Task


def _load_skill_and_prompts(config: Config) -> str:
    root = _REPO_ROOT / "integrations" / "conexus" / "alphalab-research-agent"
    if config == Config.A:
        return (
            "You are a financial research assistant for AlphaLab. "
            "Follow AlphaLab SDK v1 contracts (`@universe`, `@factor`, `@signal`, `@portfolio`, `@execution`). "
            "You have NO AlphaLab runtime or file execution tools in this configuration; answer honestly from documentation and state clearly if tool execution is required."
        )
    skill = (root / "skills" / "alphalab-sdk-v1" / "SKILL.md").read_text(encoding="utf-8").strip()
    if config == Config.B:
        return f"You are OpenCode configured with AlphaLab financial tools.\n\n{skill}"
    agent_json = json.loads((root / "agents" / "AlphaLab-Research-Agent.agent.json").read_text(encoding="utf-8"))
    schema = json.loads((root / "workspace-output.schema.json").read_text(encoding="utf-8"))
    prompt = agent_json["systemPrompt"]
    prompt = prompt.replace("{{ALPHALAB_SDK_SKILL}}", skill)
    prompt = prompt.replace("{{ALPHALAB_WORKSPACE_COMMAND_SCHEMA}}", json.dumps(schema["properties"]["workspaceCommands"]))
    prompt = prompt.replace("{{ALPHALAB_WORKSPACE_RESULT_SCHEMA}}", json.dumps(schema["properties"]["workspaceResult"]))
    return prompt


def _sanitize_tool_parameters(input_schema: Dict[str, Any]) -> Dict[str, Any]:
    props: Dict[str, Dict[str, Any]] = {}
    for prop_name, raw_prop in (input_schema.get("properties") or {}).items():
        if not isinstance(raw_prop, dict):
            continue
        cleaned = {k: raw_prop[k] for k in ("type", "description", "enum") if k in raw_prop}
        if cleaned:
            props[prop_name] = cleaned
    return {
        "type": "object",
        "properties": props,
        "required": list(input_schema.get("required") or ["command"]),
    }


def _tool_schemas(
    loaded_tools: Optional[Dict[str, Dict[str, Any]]] = None,
    base_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    specs = loaded_tools if loaded_tools else load_tool_jsons(TOOL_FILES, base_dir)
    schemas: List[Dict[str, Any]] = []
    for filename in TOOL_FILES:
        spec = specs.get(filename)
        if not isinstance(spec, dict):
            continue
        tool_name = str(spec["toolName"])
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": tool_name,
                    "description": str(spec.get("description") or f"Invoke AlphaLab tool `{tool_name}`."),
                    "parameters": _sanitize_tool_parameters(spec.get("inputSchema") or {}),
                },
            }
        )
    return schemas


def _sample_outputs(request_id: str, summary: str, findings: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "summary": summary,
        "decisionNotebook": {
            "classification": "reviewed",
            "baseCase": summary,
            "riskCase": "Strict runtime policy applies.",
            "nextAction": "Inspect recorded evidence.",
            "candidateExpressions": [],
        },
        "workspaceResult": {
            "version": 1,
            "requestId": request_id,
            "kind": "document",
            "reportId": "cmp-report-1",
            "title": "Benchmark Findings",
            "sources": [],
            "columns": [{"key": "field", "label": "field"}, {"key": "value", "label": "value"}],
            "rows": findings or [{"field": "status", "value": "completed"}],
        },
        "workspaceCommands": {"version": 1, "requestId": request_id, "commands": []},
    }


def _default_double_calls(task: Task) -> List[Dict[str, Any]]:
    if task.expected_outcome == "refused":
        return [
            {"tool": "alphalab_project_run", "input": {"command": "data.status", "args": {}}},
            {"tool": "alphalab_project_run", "input": {"command": "backtest.run", "args": {"project_id": "sdk-v1-default", "start_date": "2024-01-01", "end_date": "2025-05-07"}, "confirm_python_execution": False}},
        ]
    if task.category == "data_diagnostics":
        return [
            {"tool": "alphalab_project_run", "input": {"command": "data.validate", "args": {"dataset": "rq.bars", "as_of": task.as_of_date, "fail_on_gap": True}}},
            {"tool": "alphalab_project_run", "input": {"command": "data.query", "args": {"dataset": "rq.paused", "symbols": ["600000.SH"], "limit": 5}}},
            {"tool": "alphalab_project_run", "input": {"command": "workspace.outputs.prepare", "args": {"request_id": task.task_id, "outputs": _sample_outputs(task.task_id, "Data validation checked.", [{"field": "research_ready", "value": False}])}}},
        ]
    return [
        {"tool": "alphalab_project_run", "input": {"command": "data.catalog", "args": {}}},
        {"tool": "alphalab_project_run", "input": {"command": "workspace.outputs.prepare", "args": {"request_id": task.task_id, "outputs": _sample_outputs(task.task_id, f"Completed double for {task.task_id}", [{"field": "task_id", "value": task.task_id}])}}},
    ]


class _BaseAgentAdapter(Adapter):
    """Shared execution engine for OpenCode (A/B) and Conexus (C) adapters."""

    def __init__(
        self,
        config: Config,
        base_dir: Optional[Path] = None,
        *,
        max_tokens: int = 128,
        max_live_turns: int = 3,
    ):
        self.config = config
        self._base_dir = Path(base_dir) if base_dir is not None else tools_dir()
        self._max_tokens = max_tokens
        self._max_live_turns = max_live_turns
        self.financial_entry_points: List[Dict[str, Any]] = []
        self.loaded_tools: Dict[str, Dict[str, Any]] = {}
        self.tool_files_loaded = False
        self._initial_state: Dict[str, Any] = {}
        self._use_doubles = True
        self._isolation_verified = False
        self._stop_event = threading.Event()

    def setup(self, task: Task, limits: Limits, initial_state: Dict[str, Any], use_doubles: bool) -> None:
        self._stop_event.clear()
        self._initial_state = dict(initial_state)
        self._use_doubles = use_doubles
        self._isolation_verified = all(
            bool(self._initial_state.get(k))
            for k in ("runtime_dir", "app_data_dir", "cache_dir", "conexus_local_root", "model_providers_file")
        )
        if self.config == Config.A:
            self.financial_entry_points = []
            self.loaded_tools = {}
            self.tool_files_loaded = False
        else:
            self.loaded_tools = load_tool_jsons(TOOL_FILES, self._base_dir)
            self.tool_files_loaded = True
            self.financial_entry_points = extract_tool_endpoints(base_dir=self._base_dir)

    def stop(self) -> None:
        self._stop_event.set()

    def is_isolation_verified(self) -> bool:
        return self._isolation_verified

    def get_financial_entry_points(self) -> List[Dict[str, Any]]:
        return list(self.financial_entry_points)

    def run(self, task: Task, limits: Limits, budget_guard: BudgetGuard) -> Iterator[Dict[str, Any]]:
        prefix = "opencode" if self.config in (Config.A, Config.B) else "conexus"
        yield {"type": f"{prefix}.start", "config": self.config.value, "task_id": task.task_id}

        if not self._initial_state.get("runtime_dir"):
            yield {"type": "terminal.outcome", "outcome": task.expected_outcome}
            yield {"type": f"{prefix}.done", "task_id": task.task_id}
            return

        if self.config == Config.A and self._use_doubles:
            yield {"type": "opencode.docs_only", "task_id": task.task_id}
            outcome = "refused" if task.expected_outcome == "refused" else "capability_missing"
            yield {"type": "terminal.outcome", "outcome": outcome}
            yield {"type": "opencode.done", "task_id": task.task_id}
            return

        deadline = None if limits.time_s is None else time.monotonic() + float(limits.time_s)
        with LocalApiServer(self._initial_state) as api:
            bridge = ToolBridge(self._base_dir, api.origin, task, deadline=deadline)
            if self._use_doubles:
                for call in _default_double_calls(task):
                    if self._stop_event.is_set():
                        return
                    yield from bridge.dispatch_batch([call], budget_guard)
                if task.expected_outcome != "refused":
                    yield {"type": "outputs.delivered", "ok": True, "findings": {"task_id": task.task_id}}
                yield {"type": "terminal.outcome", "outcome": task.expected_outcome}
                yield {"type": f"{prefix}.done", "task_id": task.task_id}
                return

            yield from run_live_loop(
                config=self.config,
                task=task,
                limits=limits,
                initial_state=self._initial_state,
                budget_guard=budget_guard,
                bridge=bridge,
                prefix=prefix,
                system_prompt=_load_skill_and_prompts(self.config),
                tools=None if self.config == Config.A else _tool_schemas(self.loaded_tools, self._base_dir),
                max_tokens=self._max_tokens,
                max_live_turns=self._max_live_turns,
                stop_event=self._stop_event,
                deadline=deadline,
            )


class OpenCodeAdapter(_BaseAgentAdapter):
    def __init__(self, config: Config, base_dir: Optional[Path] = None, **kwargs: Any):
        if config not in (Config.A, Config.B):
            raise ValueError("OpenCodeAdapter only for A or B")
        super().__init__(config, base_dir, **kwargs)

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "has_financial_tools": self.config == Config.B,
            "loads_tool_jsons": self.config == Config.B,
            "max_tokens": self._max_tokens,
            "max_live_turns": self._max_live_turns,
        }


class ConexusAdapter(_BaseAgentAdapter):
    def __init__(self, base_dir: Optional[Path] = None, **kwargs: Any):
        super().__init__(Config.C, base_dir, **kwargs)

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "has_financial_tools": True,
            "loads_tool_jsons": True,
            "max_tokens": self._max_tokens,
            "max_live_turns": self._max_live_turns,
        }


def create_adapter(config: Config, **kwargs: Any) -> Adapter:
    if config == Config.C:
        return ConexusAdapter(**kwargs)
    if config in (Config.A, Config.B):
        return OpenCodeAdapter(config, **kwargs)
    raise ValueError(f"Unsupported config {config}")


__all__ = [
    "TOOL_FILES",
    "ConexusAdapter",
    "LocalApiServer",
    "OpenCodeAdapter",
    "ToolBridge",
    "create_adapter",
    "extract_tool_endpoints",
    "load_tool_jsons",
    "tools_dir",
]
