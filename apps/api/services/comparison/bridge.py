"""Isolated AlphaLab FastAPI HTTP bridge and Node tool VM dispatcher."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from fastapi.testclient import TestClient

from .budget import BudgetGuard
from .endpoint_parser import _tool_runner_path
from .models import Task

_API_PATH_LOCK = threading.RLock()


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

    def __init__(
        self,
        base_dir: Path,
        api_origin: str,
        task: Task,
        authorize: Optional[Callable[[Dict[str, Any]], bool]] = None,
        *,
        deadline: Optional[float] = None,
        default_timeout_s: float = 45.0,
    ):
        self._base_dir = Path(base_dir)
        self._api_origin = api_origin
        self._task = task
        self._authorize = authorize
        self._deadline = deadline
        self._default_timeout_s = float(default_timeout_s)
        self._tool_timeouts: Dict[str, float] = {}

    def _tool_timeout_s(self, tool_file: str) -> float:
        cached = self._tool_timeouts.get(tool_file)
        if cached is not None:
            return cached
        timeout_s = self._default_timeout_s
        path = self._base_dir / tool_file
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                raw_ms = data.get("timeoutMs")
                if raw_ms is not None:
                    timeout_s = max(0.001, float(raw_ms) / 1000.0)
            except (OSError, TypeError, ValueError):
                pass
        self._tool_timeouts[tool_file] = timeout_s
        return timeout_s

    def _effective_timeout_s(self, tool_file: str) -> float:
        timeout_s = self._tool_timeout_s(tool_file)
        if self._deadline is not None:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Trial deadline reached before invoking {tool_file}")
            return min(timeout_s, remaining)
        return timeout_s

    def _is_permitted(self, command: str) -> Tuple[bool, str]:
        ops = self._task.allowed_operations or {}
        deny = set(ops.get("commands_deny", []))
        allow = set(ops.get("commands_allow", []))
        if command in deny:
            return False, f"Command denied by task policy: {command}"
        if allow and command not in allow:
            return False, f"Command not in task allowlist: {command}"
        return True, ""

    def dispatch_batch(self, calls: List[Dict[str, Any]], budget_guard: BudgetGuard) -> Iterator[Dict[str, Any]]:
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
        timeout_s = self._effective_timeout_s(tool_file)
        try:
            proc = subprocess.run(
                ["node", str(_tool_runner_path()), str(self._base_dir / tool_file), json.dumps(payload)],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Tool {tool_file} exceeded {timeout_s:.2f}s timeout") from exc
        if proc.returncode != 0:
            return {"status": "failed", "error_code": "TOOL_RUNNER_ERROR", "error_summary": proc.stderr.strip()[:300]}
        return json.loads(proc.stdout)
