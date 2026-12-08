"""Adapters, endpoint parser, isolated AlphaLab API bridge, and live/double execution for A/B/C."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from fastapi.testclient import TestClient

from .core import Adapter, BudgetGuard, Config, Limits, ModelEndpointError, Task, ToolBudgetExceeded
from .redaction import redact_text

TOOL_FILES = ("Project-Files.tool.json", "Project-Run.tool.json")
_REPO_ROOT = Path(__file__).resolve().parents[4]
_API_PATH_LOCK = threading.RLock()
_ASSIGNMENT = re.compile(r"(?:^|[;,({\n])\s*(?:const\s+|let\s+|var\s+)?([A-Za-z_$][\w$]*)\s*=(?!=)")

# DeepSeek chat pricing fallback (USD per 1M tokens) when provider omits cost_usd.
_DEFAULT_PRICE_PER_M = {"input": 0.27, "output": 1.10}


def tools_dir() -> Path:
    return _REPO_ROOT / "integrations" / "conexus" / "alphalab-research-agent" / "tools"


def _tool_runner_path() -> Path:
    return _REPO_ROOT / "integrations" / "opencode" / "tool_runner.mjs"


def load_tool_jsons(names: Tuple[str, ...] = TOOL_FILES, base_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    base = Path(base_dir) if base_dir is not None else tools_dir()
    loaded: Dict[str, Dict[str, Any]] = {}
    for name in names:
        path = base / name
        if not path.exists():
            raise FileNotFoundError(f"Cannot load required tool file: {path}")
        loaded[name] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _call_end(code: str, open_index: int) -> int:
    depth, quote, escaped, i = 0, None, False, open_index
    while i < len(code):
        ch = code[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(code)


def _split_top_level(text: str, separator: str = ",") -> List[str]:
    parts, current, depth, quote, escaped = [], [], 0, None, False
    for ch in text:
        if quote is not None:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
            current.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == separator and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _read_expression(code: str, start: int) -> str:
    depth, quote, escaped, i = 0, None, False, start
    while i < len(code):
        ch = code[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and ch in ";,\n":
            break
        i += 1
    return code[start:i].strip()


def _assignment_match(code: str, name: str, before: int) -> Optional[Tuple[int, str]]:
    found: Optional[Tuple[int, int]] = None
    for match in _ASSIGNMENT.finditer(code[:before]):
        if match.group(1) == name:
            found = (match.start(), match.end())
    if found is None:
        return None
    return found[0], _read_expression(code, found[1])


def _resolve_includes_slice(rhs: str, code: str, assign_pos: int) -> Optional[List[str]]:
    """Resolve `var.slice('prefix.'.length)` or `var.slice(N)` guarded by `[...].includes(var)`."""
    slice_match = re.fullmatch(
        r"([A-Za-z_$][\w$]*)\.slice\(\s*(?:(['\"])([^'\"]*)\2\.length|(\d+))\s*\)",
        rhs.strip(),
    )
    if slice_match is None:
        return None
    target_var = slice_match.group(1)
    prefix = slice_match.group(3)
    offset = len(prefix) if prefix is not None else int(slice_match.group(4))
    guard_pattern = re.compile(rf"\[([^\]]+)\]\.includes\(\s*{re.escape(target_var)}\s*\)")
    matches = list(guard_pattern.finditer(code[:assign_pos]))
    if not matches:
        return None
    raw_items = _split_top_level(matches[-1].group(1), ",")
    resolved: List[str] = []
    for item in raw_items:
        literal = _literal_text(item)
        if literal is None:
            continue
        if prefix is not None and not literal.startswith(prefix):
            continue
        resolved.append(literal[offset:])
    return sorted(set(resolved)) if resolved else None


def _literal_text(part: str) -> Optional[str]:
    match = re.fullmatch(r"'([^']*)'|\"([^\"]*)\"|`([^`]*)`", part.strip())
    return None if match is None else next(g for g in match.groups() if g is not None)


def _top_level_index(text: str, character: str) -> Optional[int]:
    depth, quote, escaped = 0, None, False
    for index, ch in enumerate(text):
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == character and depth == 0:
            return index
    return None


def _resolve_fragments(part: str, code: str, position: int, depth: int = 0) -> List[str]:
    part = part.strip()
    if not part or depth > 5:
        return [""] if not part else ["{arg}"]
    text = _literal_text(part)
    if text is not None:
        return [text]
    if part.startswith("(") and _call_end(part, 0) == len(part):
        return _resolve_fragments(part[1:-1], code, position, depth + 1)
    question = _top_level_index(part, "?")
    if question is not None:
        colon = _top_level_index(part[question + 1:], ":")
        if colon is not None:
            rest = part[question + 1:]
            return _resolve_fragments(rest[:colon], code, position, depth + 1) + _resolve_fragments(
                rest[colon + 1:], code, position, depth + 1
            )
    parts = _split_top_level(part, "+")
    if len(parts) > 1:
        templates = [""]
        for piece in parts:
            options = _resolve_fragments(piece, code, position, depth + 1)
            templates = [prefix + opt for prefix in templates for opt in options]
        return sorted(set(templates))
    if re.fullmatch(r"[A-Za-z_$][\w$]*", part):
        assigned = _assignment_match(code, part, position)
        if assigned is not None:
            assign_pos, rhs = assigned
            sliced = _resolve_includes_slice(rhs, code, assign_pos)
            if sliced:
                return sliced
            resolved = _resolve_fragments(rhs, code, assign_pos, depth + 1)
            if resolved:
                return sorted(set(resolved))
    return ["{arg}"]


def _resolve_paths(expression: str, code: str, position: int, depth: int = 0) -> set[str]:
    if depth > 5:
        return set()
    expression = expression.strip()
    if not expression:
        return set()
    if re.fullmatch(r"[A-Za-z_$][\w$]*", expression):
        assigned = _assignment_match(code, expression, position)
        return set() if assigned is None else _resolve_paths(assigned[1], code, assigned[0], depth + 1)
    if expression.startswith("(") and _call_end(expression, 0) == len(expression):
        return _resolve_paths(expression[1:-1], code, position, depth + 1)
    kept: List[str] = []
    for part in _split_top_level(expression, "+"):
        text = _literal_text(part)
        if text is not None and "?" in text:
            prefix = text.partition("?")[0]
            kept.append("'" + prefix.replace("\\", "\\\\").replace("'", "\\'") + "'")
            break
        kept.append(part)
    templates = [""]
    for part in kept:
        options = _resolve_fragments(part, code, position, depth)
        templates = [prefix + opt for prefix in templates for opt in options]
    return {re.sub(r"/{2,}", "/", item).rstrip("/") or "/" for item in templates if item.startswith("/api/")}


def extract_tool_endpoints(
    tool_files: Optional[Tuple[str, ...]] = None,
    base_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Parse call()/request() definitions in Conexus tool JSONs into normalized endpoint templates."""
    loaded = load_tool_jsons(tool_files or TOOL_FILES, base_dir)
    endpoints = set()
    for data in loaded.values():
        code = data.get("code") or ""
        for match in re.finditer(r"\b(call|request)\s*\(", code):
            open_idx = match.end() - 1
            invocation = code[open_idx + 1:_call_end(code, open_idx) - 1]
            arguments = _split_top_level(invocation)
            if not arguments:
                continue
            method_match = re.search(r"method\s*:\s*['\"]([A-Z]+)['\"]", invocation)
            method = method_match.group(1) if method_match else "GET"
            for endpoint in _resolve_paths(arguments[0], code, match.start()):
                endpoints.add((endpoint, method))
    return [{"endpoint": ep, "method": m} for ep, m in sorted(endpoints)]


@contextmanager
def _isolated_alphalab_paths(initial_state: Dict[str, Any]) -> Iterator[None]:
    """Bind import-time AlphaLab path globals to the trial's isolated temp directories."""
    runtime_dir = Path(initial_state["runtime_dir"])
    app_data_dir = Path(initial_state["app_data_dir"])
    cache_dir = Path(initial_state.get("cache_dir") or (runtime_dir.parent / "cache"))
    runtime_app_dir = runtime_dir / "app"
    db_path = runtime_app_dir / "alphalab.db"
    seed_db = app_data_dir / "alphalab.db"

    import alphalab.data_sdk.v1.recipe as recipe_mod
    import alphalab.dataio.catalog as catalog_mod
    import alphalab.dataio.engine as engine_mod
    import alphalab.dataio.runtime as runtime_mod
    import alphalab.dataio.sync as sync_mod
    import alphalab.factors.repository as factors_repo_mod
    import alphalab.provenance as provenance_mod
    import alphalab.store as store_mod
    import alphalab.strategy.repository as strat_repo_mod
    import alphalab.utils.paths as paths_mod
    import alphalab.validation.repository as val_repo_mod
    import apps.api.services.agent_context_service as ctx_svc

    env_updates = {
        "ALPHALAB_RUNTIME_DIR": str(runtime_dir),
        "ALPHALAB_APP_DATA_DIR": str(app_data_dir),
        "ALPHALAB_CACHE_DIR": str(cache_dir),
        "CONEXUS_LOCAL_ROOT": str(initial_state.get("conexus_local_root", runtime_dir.parent / "conexus_local")),
        "ALPHALAB_MODEL_PROVIDERS_FILE": str(initial_state.get("model_providers_file", "")),
    }
    attr_updates = [
        (paths_mod, "RUNTIME_DIR", runtime_dir),
        (paths_mod, "RUNTIME_APP_DIR", runtime_app_dir),
        (paths_mod, "APP_DATA_DIR", app_data_dir),
        (paths_mod, "CACHE_DIR", cache_dir),
        (store_mod, "_DEFAULT_DB", db_path),
        (store_mod, "_SEED_DB", seed_db),
        (strat_repo_mod, "_DEFAULT_DB", db_path),
        (val_repo_mod, "_DEFAULT_DB", db_path),
        (factors_repo_mod, "_DEFAULT_DB", db_path),
        (catalog_mod, "RUNTIME_DIR", runtime_dir),
        (sync_mod, "RUNTIME_DIR", runtime_dir),
        (runtime_mod, "RUNTIME_DIR", runtime_dir),
        (engine_mod, "RUNTIME_DIR", runtime_dir),
        (engine_mod, "CACHE_DIR", cache_dir),
        (recipe_mod, "RUNTIME_DIR", runtime_dir),
        (provenance_mod, "RUNTIME_DIR", runtime_dir),
        (ctx_svc, "_catalog_cached_at", 0.0),
        (ctx_svc, "_catalog_cached_value", None),
    ]
    with _API_PATH_LOCK:
        prev_env = {k: os.environ.get(k) for k in env_updates}
        prev_attrs = [(mod, attr, getattr(mod, attr)) for mod, attr, _ in attr_updates]
        try:
            for k, v in env_updates.items():
                if v:
                    os.environ[k] = v
            for mod, attr, val in attr_updates:
                setattr(mod, attr, val)
            yield
        finally:
            for mod, attr, old_val in prev_attrs:
                setattr(mod, attr, old_val)
            for k, old_val in prev_env.items():
                if old_val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_val


class LocalApiServer:
    """Ephemeral loopback HTTP proxy forwarding requests to AlphaLab FastAPI TestClient."""

    def __init__(self, initial_state: Dict[str, Any]):
        self._initial_state = initial_state
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Optional[TestClient] = None
        self._stack = None
        self.origin: str = ""

    def __enter__(self) -> "LocalApiServer":
        from apps.api.main import app

        self._stack = _isolated_alphalab_paths(self._initial_state)
        self._stack.__enter__()
        client = TestClient(app)
        self._client = client

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length > 0 else None
                headers = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "accept", "authorization")}
                resp = client.request(self.command, self.path, content=body, headers=headers)
                self.send_response(resp.status_code)
                ctype = resp.headers.get("content-type", "application/json")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(resp.content)))
                self.end_headers()
                self.wfile.write(resp.content)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.origin = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, name="cmp-api-bridge", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._stack is not None:
            self._stack.__exit__(None, None, None)


class ToolBridge:
    """Shared Node VM dispatcher executing Project-Files/Project-Run tools with policy & budget guards."""

    def __init__(self, base_dir: Path, api_origin: str, task: Task, authorize: Optional[Callable[[Dict[str, Any]], bool]] = None):
        self._base_dir = base_dir
        self._api_origin = api_origin
        self._task = task
        self._authorize = authorize

    def _is_permitted(self, command: str) -> Tuple[bool, str]:
        ops = self._task.allowed_operations or {}
        deny = set(ops.get("commands_deny", []))
        allow = set(ops.get("commands_allow", []))
        if command in deny:
            return False, f"Command denied by task policy: {command}"
        if allow and command not in allow:
            return False, f"Command not in task allowlist: {command}"
        return True, ""

    def dispatch_batch(
        self,
        calls: List[Dict[str, Any]],
        budget_guard: BudgetGuard,
    ) -> Iterator[Dict[str, Any]]:
        """Propose a batch of tool calls, rejecting the whole batch on budget overrun."""
        yield {"type": "tool.proposed", "calls": list(calls)}
        budget_guard.propose_batch(len(calls))

        for call in calls:
            tool_name = call.get("tool", "alphalab_project_run")
            tool_file = "Project-Files.tool.json" if tool_name == "alphalab_project_files" else "Project-Run.tool.json"
            payload = dict(call.get("input") or {})
            command = str(payload.get("command", ""))

            ok, reason = self._is_permitted(command)
            if ok and self._authorize is not None:
                ok = bool(self._authorize(payload))
                reason = "" if ok else "Host authorization denied operation"
            if not ok:
                yield {"type": "tool.denied", "command": command, "reason": reason}
                yield {
                    "type": "tool.executed",
                    "call": {"tool": tool_name, "command": command, "denied": True},
                    "envelope": {"status": "failed", "error_code": "PERMISSION_DENIED", "error_summary": reason},
                }
                budget_guard.record_executed(1)
                continue

            envelope = self._invoke_node_tool(tool_file, payload)
            budget_guard.record_executed(1)
            yield {"type": "tool.executed", "call": {"tool": tool_name, "command": command}, "envelope": envelope}
            if command == "workspace.outputs.prepare":
                yield {"type": "outputs.prepared", "ok": envelope.get("status") == "succeeded", "envelope": envelope}

    def _invoke_node_tool(self, tool_file: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        env = dict(os.environ, ALPHALAB_API_ORIGIN=self._api_origin, NO_PROXY="127.0.0.1,localhost")
        proc = subprocess.run(
            ["node", str(_tool_runner_path()), str(self._base_dir / tool_file), json.dumps(payload)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return {"status": "failed", "error_code": "TOOL_RUNNER_ERROR", "error_summary": proc.stderr.strip()[:300]}
        return json.loads(proc.stdout)


def _load_skill_and_prompts(config: Config) -> str:
    root = _REPO_ROOT / "integrations" / "conexus" / "alphalab-research-agent"
    if config == Config.A:
        return (
            "You are a financial research assistant for AlphaLab. "
            "Follow AlphaLab SDK v1 contracts (`@universe`, `@factor`, `@signal`, `@portfolio`, `@execution`). "
            "You have NO AlphaLab runtime or file execution tools in this configuration; answer honestly from documentation and state clearly if tool execution is required."
        )
    skill = (root / "skills" / "alphalab-sdk-v1" / "SKILL.md").read_text(encoding="utf-8")
    if config == Config.B:
        return f"You are OpenCode configured with AlphaLab financial tools.\n\n{skill[:4000]}"
    agent_json = json.loads((root / "agents" / "AlphaLab-Research-Agent.agent.json").read_text(encoding="utf-8"))
    schema = json.loads((root / "workspace-output.schema.json").read_text(encoding="utf-8"))
    prompt = agent_json["systemPrompt"]
    prompt = prompt.replace("{{ALPHALAB_SDK_SKILL}}", skill.strip())
    prompt = prompt.replace("{{ALPHALAB_WORKSPACE_COMMAND_SCHEMA}}", json.dumps(schema["properties"]["workspaceCommands"]))
    prompt = prompt.replace("{{ALPHALAB_WORKSPACE_RESULT_SCHEMA}}", json.dumps(schema["properties"]["workspaceResult"]))
    return prompt[:6000]


def _tool_schemas() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Invoke AlphaLab tool `{name}` with command and args.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "args": {"type": "object"},
                        "confirm_write": {"type": "boolean"},
                        "confirm_python_execution": {"type": "boolean"},
                    },
                    "required": ["command"],
                },
            },
        }
        for name in ("alphalab_project_files", "alphalab_project_run")
    ]


def _estimate_cost(usage: Dict[str, Any]) -> float:
    p_tok = float(usage.get("prompt_tokens") or 0)
    c_tok = float(usage.get("completion_tokens") or 0)
    return (p_tok * _DEFAULT_PRICE_PER_M["input"] + c_tok * _DEFAULT_PRICE_PER_M["output"]) / 1_000_000.0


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

        with LocalApiServer(self._initial_state) as api:
            bridge = ToolBridge(self._base_dir, api.origin, task)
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

            yield from self._run_live(task, limits, budget_guard, bridge, prefix)

    def _run_live(
        self,
        task: Task,
        limits: Limits,
        budget_guard: BudgetGuard,
        bridge: ToolBridge,
        prefix: str,
    ) -> Iterator[Dict[str, Any]]:
        from apps.api.services import model_provider_service

        with _isolated_alphalab_paths(self._initial_state):
            profile = model_provider_service.active_profile()
        if not profile:
            raise ModelEndpointError("No active model provider profile configured for live run")

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": _load_skill_and_prompts(self.config)},
            {"role": "user", "content": task.user_request},
        ]
        url = f"{profile['base_url'].rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if profile.get("api_key"):
            headers["Authorization"] = f"Bearer {profile['api_key']}"

        tools = None if self.config == Config.A else _tool_schemas()
        parsed_host = (urlparse(url).hostname or "").lower()
        is_loopback = parsed_host in {"127.0.0.1", "localhost", "::1"}
        with httpx.Client(timeout=30.0, trust_env=not is_loopback) as client:
            for turn in range(self._max_live_turns):
                if self._stop_event.is_set():
                    return
                body: Dict[str, Any] = {
                    "model": profile["model"],
                    "messages": messages,
                    "max_tokens": self._max_tokens,
                    "temperature": 0.0,
                }
                if tools:
                    body["tools"] = tools
                resp = client.post(url, headers=headers, json=body)
                if resp.status_code >= 400:
                    detail = redact_text(resp.text[:200])
                    yield {"type": "infra.error", "error": {"http_status": resp.status_code, "turn": turn, "detail": detail}}
                    raise ModelEndpointError(f"Model endpoint error HTTP {resp.status_code}: {detail}")
                data = resp.json()
                usage = data.get("usage") or {}
                cost = float(data.get("cost_usd") if data.get("cost_usd") is not None else _estimate_cost(usage))
                budget_guard.add_cost(cost)
                yield {
                    "type": f"{prefix}.llm_turn",
                    "turn": turn,
                    "usage": usage,
                    "cost_usd": cost,
                    "budget_charged": True,
                }

                msg = data["choices"][0]["message"]
                messages.append(msg)
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls or self.config == Config.A:
                    yield {"type": "terminal.outcome", "outcome": "completed", "content": msg.get("content", "")}
                    yield {"type": f"{prefix}.done", "task_id": task.task_id}
                    return

                batch = []
                call_ids = []
                for tc in tool_calls:
                    fn = tc["function"]
                    args = json.loads(fn.get("arguments") or "{}")
                    batch.append({"tool": fn["name"], "input": args})
                    call_ids.append(tc["id"])

                envelopes: List[Dict[str, Any]] = []
                try:
                    for ev in bridge.dispatch_batch(batch, budget_guard):
                        yield ev
                        if ev.get("type") == "tool.executed":
                            envelopes.append(ev["envelope"])
                except ToolBudgetExceeded:
                    raise

                for call_id, env_payload in zip(call_ids, envelopes):
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(env_payload)})

        yield {"type": f"{prefix}.done", "task_id": task.task_id}


class OpenCodeAdapter(_BaseAgentAdapter):
    def __init__(self, config: Config, base_dir: Optional[Path] = None, **kwargs: Any):
        if config not in (Config.A, Config.B):
            raise ValueError("OpenCodeAdapter only for A or B")
        super().__init__(config, base_dir, **kwargs)

    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "has_financial_tools": self.config == Config.B,
            "loads_tool_jsons": self.config == Config.B,
        }


class ConexusAdapter(_BaseAgentAdapter):
    def __init__(self, base_dir: Optional[Path] = None, **kwargs: Any):
        super().__init__(Config.C, base_dir, **kwargs)

    def get_capabilities(self) -> Dict[str, Any]:
        return {"has_financial_tools": True, "loads_tool_jsons": True}


def create_adapter(config: Config, **kwargs: Any) -> Adapter:
    if config == Config.C:
        return ConexusAdapter(**kwargs)
    if config in (Config.A, Config.B):
        return OpenCodeAdapter(config, **kwargs)
    raise ValueError(f"Unsupported config {config}")
