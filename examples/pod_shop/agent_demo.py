"""Let AlphaLab's real local agent propose new pods, and save the full trace.

    python -m examples.pod_shop.agent_demo
    python -m examples.pod_shop.agent_demo --live

Without ``--live`` the language model is replaced by a fixed script, and the trace says so. The
Conexus host, its approval step, its tool code, the HTTP API, the strategy engine and the hiring
test are all real. ``--live`` uses any OpenAI-compatible model named by MODEL_BASE_URL, MODEL_ID
and MODEL_API_KEY. Every approval the user would click is answered here and recorded.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
REQUEST = ("Propose two new pods for the fund: one that buys bargains, and one that avoids companies with "
           "heavy debt. Put both through the hiring test, then explain in a short report whether either "
           "should get money.")
FILES_NODE = "alphalab-project-files"
RUN_NODE = "alphalab-project-run"


def tool_results(messages: list[dict]) -> list[dict]:
    """Decode every tool message the host has sent back to the model."""
    found = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            found.append(json.loads(message["content"]))
        except (TypeError, ValueError):
            found.append({"text": message["content"]})
    return found


def find(value: object, key: str) -> object:
    """First value stored under ``key`` anywhere in a decoded tool result."""
    if isinstance(value, str) and value[:1] in "{[":
        try:
            value = json.loads(value)
        except ValueError:
            return None
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    if isinstance(value, dict) and key in value:
        return value[key]
    return next((hit for item in items if (hit := find(item, key)) is not None), None)


def pod_project(project: str, name: str, idea: str, weights: dict[str, float]) -> dict:
    """The arguments an agent sends to create a pod from AlphaLab's own factor templates."""

    signal = f'''@signal(id="monthly_momentum", label="{name}", schedule=Monthly.last_trading_day(at="close"))
def monthly_momentum(context, state, *, top_n: int = 30):
    """{idea}"""
    scores = context.combine_factors(weights={weights!r}, normalization="rank").dropna().sort_index()
    selected = list(scores.nlargest(top_n).index)
    return SignalResult(selected=selected, scores=scores, state=state)
'''
    portfolio = '''@portfolio(id="equal_weight", label="Equal amounts, 2% cash")
def equal_weight(context, signal, state, *, max_weight: float = 0.10):
    """Hold equal amounts and keep 2% in cash for trading costs."""
    selected = list(signal.selected)
    weight = min(max_weight, 0.98 / len(selected)) if selected else 0.0
    return PortfolioDecision(target_weights={symbol: weight for symbol in selected}, state=state)
'''
    return {"project_id": project, "name": name, "description": idea,
            "factors": [{"template_id": factor} for factor in weights],
            "data_requirements": {"fundamentals": list(weights)},
            "function_replacements": [
                {"entrypoint_id": "monthly_momentum", "function_source": signal},
                {"entrypoint_id": "equal_weight", "function_source": portfolio}],
            "settings": {"lookback_days": 130}}


PROPOSALS = (
    ("agent-bargains", "Bargain hunter", "Cheap on both assets and profits.", {"bp": 1.0, "ep": 1.0}),
    ("agent-low-debt", "Low debt", "Companies that owe the least.", {"leverage": -1.0}),
)


class ScriptedModel:
    """A stand-in for a language model. Each step reads the real result of the previous tool call."""

    def __init__(self) -> None:
        self.calls = 0
        self.results: dict[str, dict] = {}

    @staticmethod
    def invoke(node: str, command: str, args: dict, **flags: bool) -> tuple[str, dict]:
        return "use", {"node_id": node, "capability": "tool.invoke",
                       "input": {"command": command, "args": args, **flags}}

    def next_call(self, messages: list[dict]) -> tuple[str, dict]:
        self.calls += 1
        last = (tool_results(messages) or [{}])[-1]
        if self.calls in (1, 3):
            if self.calls == 3:
                self._keep(PROPOSALS[0][0], last)
            return self.invoke(FILES_NODE, "projects.create",
                               pod_project(*PROPOSALS[(self.calls - 1) // 2]),
                               confirm_write=True, confirm_python_execution=True)
        if self.calls in (2, 4):
            return self.invoke(RUN_NODE, "fund.interview",
                               {"project_id": PROPOSALS[self.calls // 2 - 1][0]},
                               confirm_python_execution=True)
        if self.calls == 5:
            self._keep(PROPOSALS[1][0], last)
            return self.invoke(RUN_NODE, "fund.evidence", {})
        if self.calls == 6:
            gap = find(last, "periods")["unseen"]["versus_equal"]["desk"]["gain"]
            return "create", {"nodes": [{
                "type": "note", "label": "New pod proposals",
                "description": "AlphaLab quantitative report", "content": self._report(gap)}]}
        if self.calls == 7:
            return "edit", {"operations": [{
                "kind": "patch", "node_id": "alphalab-workspace-commands-v1",
                "set": {"data": {"version": 1, "requestId": "pod-shop", "commands": []}}}]}
        verdicts = "; ".join(f"{name}: {self.results[project]['verdict']}"
                             for project, name, *_ in PROPOSALS)
        return "complete", {"status": "done", "summary": f"{verdicts}. Neither pod gets money."}

    def _keep(self, project: str, last: dict) -> None:
        self.results[project] = {"verdict": find(last, "verdict"), "checks": find(last, "checks"),
                                 "record": find(last, "record")}

    def _report(self, gap: float) -> str:
        lines = ["# Two new pod ideas", ""]
        for project, name, idea, *_ in PROPOSALS:
            result = self.results[project]
            failed = [f"{c['check']} ({c['found']})" for c in result["checks"] if not c["passed"]]
            record = result["record"]
            lines += [f"**{name}: {result['verdict']}.** {idea} "
                      + (f"Failed: {'; '.join(failed)}. " if failed else "Passed every check. ")
                      + f"Measured skill {record['measured_skill']:+.2f}, only "
                      f"{record['doubted_skill']:+.2f} after doubting a short record.", ""]
        lines += ["Neither gets money. A pass earns a paper record, not a budget. The fund's own desk "
                  f"did {abs(gap):.1%} a year {'worse' if gap < 0 else 'better'} than an equal split on "
                  "unseen data, so past skill is weak evidence here.", ""]
        return "\n".join(lines)


def serve_script(model: ScriptedModel, log: list[dict]) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            name, arguments = model.next_call(payload["messages"])
            log.append({"step": model.calls, "received": (tool_results(payload["messages"]) or [None])[-1],
                        "call": {"name": name, "arguments": arguments}})
            body = json.dumps({"choices": [{"message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": f"step-{model.calls}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)}}],
            }, "finish_reason": "tool_calls"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(client: httpx.Client, path: str, done, seconds: float) -> httpx.Response:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            response = client.get(path)
            if done(response):
                return response
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
    raise TimeoutError(f"No usable answer from {path} within {seconds:.0f} s")


def run(runtime: Path, *, live: bool = False, approve: bool = True,
        wait: float = 300, script: ScriptedModel | None = None) -> dict:
    """Start the agent and API on ``runtime``, submit one request and return the trace."""
    os.environ.update({"ALPHALAB_RUNTIME_DIR": str(runtime), "ALPHALAB_AGENT_MODE": "local",
                       "ALPHALAB_APP_DATA_DIR": str(runtime / "app"), "CONEXUS_MODEL_API_KEY": "", "CONEXUS_MODEL_ID": "", "CONEXUS_MODEL_BASE_URL": ""})
    import alphalab.local_agent as launcher

    launcher.RUNTIME_DIR = runtime
    log: list[dict] = []
    server = None if live else serve_script(script or ScriptedModel(), log)
    provider = {"id": "pod-demo", "name": "Pod Shop demo", "api_key": "", "model": "scripted/not-a-model"}
    if server is None:
        provider |= {"base_url": os.environ["MODEL_BASE_URL"], "model": os.environ["MODEL_ID"],
                     "api_key": os.environ["MODEL_API_KEY"]}
    else:
        provider["base_url"] = f"http://127.0.0.1:{server.server_port}/v1"
    port = free_port()
    try:
        with launcher.local_agent(ROOT, api_port=port), (runtime / "backend.log").open("w") as output:
            backend = subprocess.Popen([sys.executable, "-m", "uvicorn", "apps.api.main:app", "--host",
                                        "127.0.0.1", "--port", str(port)], cwd=ROOT, stdout=output, stderr=output)
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=30) as client:
                    wait_for(client, "/api/health", lambda r: r.status_code == 200, 60)
                    client.put("/api/model-providers", json=provider).raise_for_status()
                    created = client.post("/api/conexus/runs", json={
                        "exposureId": "alphalab-research-agent", "input": {"request": REQUEST},
                        "conversation": {"id": "pod-shop", "title": "Pod Shop", "createdAt": "2026-12-27T00:00:00Z",
                                         "messageId": "pod-shop-user", "message": REQUEST}})
                    created.raise_for_status()
                    path = f"/api/conexus/runs/{created.json()['run']['id']}"
                    approvals: list[dict] = []

                    def settled(response: httpx.Response) -> bool:
                        """Answer each approval request once, as the user would by clicking."""
                        current = response.json().get("run", {})
                        asked = current.get("pendingInteraction")
                        if asked and asked["id"] not in {item["id"] for item in approvals}:
                            answer = "Approve" if approve else "Deny"
                            approvals.append({"id": asked["id"], "question": asked["question"][:400],
                                              "answer": answer})
                            client.post(f"{path}/interactions/{asked['id']}/answer",
                                        json={"answer": answer}).raise_for_status()
                        return current.get("status") in {"completed", "failed", "blocked", "cancelled"}

                    finished = wait_for(client, path, settled, 900 if live else wait).json()["run"]
                    nodes = client.get("/api/conexus/workspace").json()["workspace"]["nodes"]
            finally:
                backend.terminate()
                backend.wait(timeout=15)
    finally:
        if server is not None:
            server.shutdown()
    reports = [node["values"]["content"] for node in nodes
               if node.get("description") == "AlphaLab quantitative report"]
    return {"model": provider["model"], "model_is_scripted": not live, "request": REQUEST,
            "status": finished["status"], "approvals": approvals, "steps": log, "reports": reports}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("runs/pod_agent_trace.json"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        runtime = Path(folder) / "runtime"
        runtime.mkdir()
        trace = run(runtime, live=args.live)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{trace['status']}: {args.out}\n")
    print("\n".join(trace["reports"]))


if __name__ == "__main__":
    main()
