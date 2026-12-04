"""Publish two financial results through the local Host and query their history after restart."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx


def objects(value):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            yield from objects(json.loads(value))
        except ValueError:
            pass
    elif isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


class ScriptedRun:
    """Only the model decisions are scripted. The tools, Host, API and storage are real."""

    def __init__(self, case, run, fail=False):
        self.run = run
        self.project = run.get("project") or case["project"]
        self.request = uuid.uuid4().hex
        self.fail = fail
        self.step = 0
        self.report = None
        self.error = None
        if "publication" in run:
            self.title = run["publication"]["title"]
            self.markdown = run["publication"]["markdown"]
            self.sources = run["publication"]["sources"]
            self.risk_case = run["publication"]["limitation"]
            return
        self.sources = ["Frozen synthetic daily bars"]
        self.risk_case = "Synthetic sample"
        self.title = f"Momentum {run['window']} days"
        start, end = case["sample"]
        self.markdown = (
            f"# {self.title}\n\n"
            f"From {start} to {end}, the strategy returned **{run['total_return']:.4%}** "
            f"over {run['counts']['return_rows']} sessions, with {run['counts']['executions']} execution records.\n\n"
            f"At month-end, rank three synthetic equities by their {run['window']}-session return. "
            "Hold the highest-ranked equity at up to 10% portfolio weight and leave the balance in cash. "
            "Execute at the next open with 0.025% commission and 0.02% slippage.\n\n"
            "This small deterministic sample tests whether the same code and market partitions "
            "reproduce the same financial result. Its weekday calendar and generated prices limit "
            "its use for estimating investment performance."
        )

    def call(self, messages):
        self.step += 1
        tool = next((m["content"] for m in reversed(messages) if m["role"] == "tool"), "{}")
        if self.step == 1:
            return "create", {
                "nodes": [
                    {
                        "type": "note",
                        "label": self.title,
                        "description": "AlphaLab report draft",
                        "content": self.markdown + "\n<!-- alphalab-report-draft -->",
                    }
                ]
            }
        if self.step == 2:
            [self.report] = json.loads(tool)["created_node_ids"]
            outputs = {
                "summary": self.title,
                "decisionNotebook": {
                    "classification": "review",
                    "baseCase": self.title,
                    "riskCase": self.risk_case,
                    "nextAction": "Compare revisions",
                    "candidateExpressions": [],
                },
                "workspaceResult": {
                    "version": 1,
                    "kind": "document",
                    "reportId": self.report,
                    "projectId": self.project,
                    "requestId": self.request,
                    "title": self.title,
                    "sources": self.sources,
                    "references": self.run["references"],
                },
                "workspaceCommands": {"version": 1, "requestId": self.request, "commands": []},
            }
            return "use", {
                "node_id": "alphalab-project-run",
                "capability": "tool.invoke",
                "input": {
                    "command": "workspace.outputs.prepare",
                    "args": {"request_id": self.request, "outputs": outputs},
                },
            }
        if self.step == 3:
            prepared = next((o for o in objects(tool) if o.get("operations")), {})
            assert prepared and prepared["status"] == "succeeded", str(tool)[:2000]
            ops = prepared["operations"]
            if self.fail:
                # Reproduce the pre-fix unsupported Note write; the rest of the batch is identical.
                ops[-1]["set"] = {"data": {"provenance": {"projectId": self.project}}}
            return "edit", {"operations": ops}
        if self.step == 4:
            if self.fail:
                assert "unsupported update fields" in str(tool), str(tool)[:1200]
            else:
                assert any(o.get("success") is True for o in objects(tool)), str(tool)[:1200]
            return "complete", {
                "status": "done",
                "summary": "Negative control" if self.fail else self.title,
            }
        raise AssertionError("Unexpected extra model call")


class ExperimentReport(ScriptedRun):
    """Look up both IDs using the Agent's published read tools before citing them."""

    lookup_step = 0

    def call(self, messages):
        if self.lookup_step == 2:
            if self.step == 0:
                evidence = next(row for row in self._tool_rows(messages) if row.get("id") == self.run["trial"])
                assert evidence["backtest_id"] == self.run["id"]
                assert evidence["total_return"] == self.run["total_return"]
            return super().call(messages)
        args = {"project_id": self.project}
        command = "experiment.list"
        if self.lookup_step == 1:
            assert any(row.get("id") == self.run["experiment"] for row in self._tool_rows(messages))
            command = "experiment.results"
            args.update(experiment_id=self.run["experiment"], trial_id=self.run["trial"])
        self.lookup_step += 1
        return "use", {"node_id": "alphalab-project-run", "capability": "tool.invoke",
                       "input": {"command": command, "args": args}}

    @staticmethod
    def _tool_rows(messages):
        return objects(next(m["content"] for m in reversed(messages) if m["role"] == "tool"))


def held_out_report(client, case):
    original = case["runs"][0]
    validation = next(r["revision"] for r in original["references"] if r["kind"] == "validation_package")
    response = client.post("/api/experiments", json={
        "project_id": case["project"], "base_revision": original["revision"], "validation_revision": validation,
        "candidates": [{"momentum_20d": {"window": window}} for window in (20, 60)],
        "validation": {"start": "2024-01-02", "end": "2024-03-29"},
        "test": {"start": "2024-04-01", "end": "2024-06-28"},
        "selection_metric": "total_return", "max_trials": 3, "data_manifest_id": case["manifest"],
        "confirm_python_execution": True,
    })
    response.raise_for_status()
    experiment_id = response.json()["id"]
    path = "/api/experiments/" + experiment_id
    client.post(path + "/run", json={"confirm_python_execution": True}).raise_for_status()
    record = wait_for(client, path, lambda v: v["execution"]["status"] in {"succeeded", "failed", "cancelled"})
    assert record["execution"]["status"] == "succeeded", record["execution"]
    assert [t["stage"] for t in record["trials"]] == ["validation", "validation", "test"]
    trial = record["trials"][-1]
    assert trial["status"] == "succeeded" and trial["candidate_id"] == record["execution"]["selection"]["candidate_id"]
    result = client.get("/api/backtests/" + trial["result_id"])
    result.raise_for_status()
    run = result.json()
    assert run["project_id"] == case["project"] and run["provenance"]["data_manifest_id"] == case["manifest"]
    title = "Momentum experiment · held-out trial"
    return ExperimentReport(case, {
        "id": run["id"], "total_return": run["total_return"], "revision": run["strategy_revision"],
        "experiment": experiment_id, "trial": trial["id"],
        "publication": {"title": title, "sources": ["Frozen synthetic daily bars"], "limitation": "Synthetic sample",
                        "markdown": f"# {title}\n\nCandidate {trial['candidate_id']} returned "
                                    f"{run['total_return']:.4%} from {trial['start_date']} to {trial['end_date']}."},
        "references": [{"kind": "experiment", "id": experiment_id}, {"kind": "trial", "id": trial["id"]},
                       {"kind": "backtest", "id": run["id"]}, {"kind": "data_manifest", "id": case["manifest"]}],
    })


def wait_for(client, url, predicate):
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        try:
            r = client.get(url)
            if r.is_success and predicate(r.json()):
                return r.json()
        except httpx.ConnectError:
            pass
        time.sleep(0.12)
    raise TimeoutError(url)


@contextmanager
def workstation(root, folder):
    from alphalab.local_agent import local_agent

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with local_agent(root, api_port=port), (folder / "api.log").open("a") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "apps.api.main:app", "--port", str(port)],
            cwd=root,
            stdout=log,
            stderr=log,
        )
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=12
            ) as client:
                wait_for(client, "/api/health", lambda _: True)
                yield client
        finally:
            server.terminate()
            server.wait(timeout=20)


def verify(folder, *, include_experiment=False):
    from apps.api.services.report_reference_service import ReportReferenceStore

    case = json.loads((folder / "case.json").read_text())
    root = Path(__file__).resolve().parents[1]
    store = ReportReferenceStore()
    expected = []
    runs = [
        ScriptedRun(case, case["runs"][0]),
        ScriptedRun(case, case["runs"][1], fail=True),
        ScriptedRun(case, case["runs"][1]),
    ]
    active = runs[0]

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                name, args = active.call(payload["messages"])
            except Exception as exc:
                active.error = exc
                name, args = "complete", {"status": "done", "summary": "Fixture assertion failed"}
            body = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": uuid.uuid4().hex,
                                        "type": "function",
                                        "function": {"name": name, "arguments": json.dumps(args)},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    thread = threading.Thread(target=model.serve_forever, daemon=True)
    thread.start()

    def workspace(client):
        response = client.get("/api/conexus/workspace")
        response.raise_for_status()
        return response.json()["workspace"]

    try:
        with workstation(root, folder) as client:
            response = client.put(
                "/api/model-providers",
                json={
                    "id": "finance-demo",
                    "name": "Scripted decisions",
                    "model": "test/local",
                    "base_url": f"http://127.0.0.1:{model.server_port}/v1",
                    "api_key": "",
                },
            )
            response.raise_for_status()
            if include_experiment:
                runs.append(held_out_report(client, case))
            for active in runs:
                prior = {n["id"]: n.get("updatedByRunId") for n in workspace(client)["nodes"]}
                response = client.post(
                    "/api/conexus/runs",
                    json={
                        "exposureId": "alphalab-research-agent",
                        "input": {"request": f"Publish {active.title}"},
                    },
                )
                response.raise_for_status()
                created = response.json()
                # Unmanaged demo runs use their own scoped read token.
                with httpx.Client(
                    base_url=client.base_url,
                    headers={"authorization": "Bearer " + created["accessToken"]},
                    trust_env=False,
                ) as scoped:
                    state = wait_for(
                        scoped,
                        "/api/conexus/runs/" + created["run"]["id"],
                        lambda data: data["run"]["status"] in {"failed", "completed", "blocked"},
                    )
                if active.error:
                    raise active.error
                assert state["run"]["status"] == "completed" and active.step == 4, state
                nodes = {n["id"]: n for n in workspace(client)["nodes"]}
                reservations = store.list_reservations(active.report)
                assert len(reservations) == len(active.run["references"])
                if active.fail:
                    assert nodes[active.report]["description"] == "AlphaLab report draft"
                    for name in ("decision-notebook", "workspace-result", "workspace-commands"):
                        key = f"alphalab-{name}-v1"
                        assert nodes[key].get("updatedByRunId") == prior[key]
                    assert all(r["status"] == "reserved" for r in reservations)
                else:
                    assert all(r["status"] == "confirmed" for r in reservations)
                    expected.append(active)
        with workstation(root, folder) as client:
            nodes = {n["id"]: n for n in workspace(client)["nodes"]}
            for run in expected:
                report = nodes[run.report]
                assert report["description"] == "AlphaLab quantitative report"
                assert report["values"]["content"] == run.markdown
                refs = report["values"]["data"]["provenance"]["references"]
                assert len(refs) == len(run.run["references"])
                assert all(ref["status"] == "verified" for ref in refs)
                backtest = next(ref for ref in refs if ref["kind"] == "backtest")
                assert backtest["id"] == run.run["id"]
                assert backtest["details"]["total_return"] == run.run["total_return"]
                assert backtest["details"]["strategy_revision"] == run.run["revision"]
                if isinstance(run, ExperimentReport):
                    experiment = next(ref for ref in refs if ref["kind"] == "experiment")
                    trial = next(ref for ref in refs if ref["kind"] == "trial")
                    assert experiment["id"] == trial["details"]["experiment_id"] == run.run["experiment"]
                    assert trial["id"] == run.run["trial"] and trial["details"]["backtest_id"] == backtest["id"]
                    assert trial["details"]["stage"] == "test" and trial["details"]["total_return"] == run.run["total_return"]
                    (folder / "experiment-evidence.json").write_text(json.dumps({
                        "project": run.project, "report": run.report, "experiment": experiment["id"],
                        "trial": trial["id"], "backtest": backtest["id"], "total_return": run.run["total_return"],
                    }, indent=2))
            assert len({run.report for run in expected}) == len(runs) - 1
            assert nodes[runs[1].report]["description"] == "AlphaLab report draft"
            print(
                json.dumps(
                    {
                        "restart_readback": [
                            {
                                "report": r.report,
                                "backtest": r.run["id"],
                                "revision": r.run["revision"],
                                "total_return": r.run["total_return"],
                            }
                            for r in expected
                        ],
                        "failed_batch": "draft only; all three outputs unchanged; zero confirmed references",
                    },
                    indent=2,
                )
            )
    finally:
        model.shutdown()
        model.server_close()
        thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Output from demo_issue17_finance")
    parser.add_argument("--experiment", action="store_true", help="Run the frozen momentum experiment and publish its held-out trial")
    args = parser.parse_args()
    directory = args.directory.resolve()
    os.environ.update(
        ALPHALAB_AGENT_MODE="local",
        ALPHALAB_RUNTIME_DIR=str(directory / "runtime"),
        ALPHALAB_APP_DATA_DIR=str(directory / "seed"),
        CONEXUS_MODEL_ID="",
        CONEXUS_MODEL_BASE_URL="",
        CONEXUS_MODEL_API_KEY="",
    )
    verify(directory, include_experiment=args.experiment)
