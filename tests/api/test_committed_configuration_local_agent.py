"""Use the pinned Conexus bundle and real launcher with disposable SQLite settings."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from alphalab.utils.configuration_backend import ConfigurationBackend
from apps.api.services.configuration_activation_service import activate_sqlite_candidate
from apps.api.services.configuration_decision_service import prepare_sqlite_candidate
from apps.api.services.configuration_migration_service import migrate_legacy_configuration
from tests.api.test_configuration_migration_service import CANARIES, native_documents, write_sources
from tests.api.test_configuration_transfer import apply_body, options
from tests.api.test_local_agent_integration import ROOT, free_port, wait_for

pytestmark = pytest.mark.skipif(
    not (ROOT / "build/conexus/node_modules/.package-lock.json").is_file(),
    reason="Build the pinned Conexus runtime for committed-backend integration.",
)

SUMMARY = "Pinned Conexus and SQLite verification completed."
REPORT = "Synthetic evidence from the local configuration verification."
ENV_KEY = "fixture-environment-credential-not-for-use"
LOGIN = ("verification-user", "verification-basic-auth-password")
TRANSFER = {
    "Origin": "http://127.0.0.1",
    "X-AlphaLab-Configuration-Consent": "local-configuration-transfer",
}

# Keep the production launcher and API lifespan. The harness wires a fake SDK
# and a test-owned stop file into the real Uvicorn Server. A blocked buffered
# stdin reader in this Windows harness can stall Python's spawned worker.
LAUNCH = """
import os, sys, threading, time
from pathlib import Path
import uvicorn
from alphalab.local_agent import serve_with_local_agent
from tests.api.test_configuration_activation import ActivationSDK

class TestServer(uvicorn.Server):
    def run(self, *args, **kwargs):
        self.config.app.state.configuration_data_options = {
            "sdk_factory": ActivationSDK, "timeout_seconds": 30,
        }
        def watch():
            stop = Path(__file__).with_name("verification-stop")
            while not self.should_exit:
                try:
                    command = stop.read_bytes()
                except FileNotFoundError:
                    command = b""
                if command == b"x":
                    os._exit(23)
                if command == b"g":
                    self.should_exit = True
                    return
                time.sleep(0.05)
        threading.Thread(target=watch, daemon=True).start()
        return super().run(*args, **kwargs)

if __name__ == "__main__":
    uvicorn.Server = TestServer
    serve_with_local_agent(Path.cwd(), host="127.0.0.1", port=int(sys.argv[1]))
"""


@contextmanager
def model_endpoint():
    turns = []
    actions = [
        (
            "use",
            {
                "node_id": "alphalab-project-run",
                "capability": "tool.invoke",
                "input": {"command": "workspace.context"},
            },
        ),
        (
            "use",
            {
                "node_id": "alphalab-project-run",
                "capability": "tool.invoke",
                "input": {"command": "backtest.run", "confirm_python_execution": True},
            },
        ),
        (
            "create",
            {
                "nodes": [
                    {
                        "type": "note",
                        "label": "Synthetic integration report",
                        "description": "AlphaLab quantitative report",
                        "content": REPORT,
                    }
                ]
            },
        ),
        ("complete", {"status": "done", "summary": SUMMARY}),
    ]

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/v1/chat/completions" or len(turns) >= len(actions):
                self.send_error(400)
                return
            turns.append((payload, self.headers.get("Authorization") == "Bearer " + CANARIES[1]))
            step = len(turns)
            name, args = actions[step - 1]
            body = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": f"step-{step}",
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

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{model.server_port}/v1", turns
        finally:
            model.shutdown()
            thread.join(5)


def activate(root, endpoint):
    node = os.getenv("ALPHALAB_TEST_NODE") or shutil.which("node")
    if node is None:
        pytest.skip("Node 22.18+ required for activation and the managed Agent.")
    documents = native_documents()
    for row in documents["models"]["profiles"]:
        row["base_url"] = endpoint
    documents["search"]["profiles"][0].update(provider="brave", model_profile_id=None)
    documents["search"]["active_id"] = "disabled"
    write_sources(root, documents)
    report = migrate_legacy_configuration(root, node_executable=node, acknowledge_offline=True)
    json_backend = ConfigurationBackend.json(root)
    json_backend.close()
    identity = {
        "node_executable": node,
        "expected_installation_id": report.installation_id,
        "expected_revision": report.revision,
        "acknowledge_offline": True,
    }
    prepared = prepare_sqlite_candidate(json_backend, **identity)
    assert prepared["state"] == "prepared"
    committed = activate_sqlite_candidate(
        json_backend,
        **identity,
        expected_decision_id=prepared["decision_id"],
        acknowledge_current_credentials=True,
    )
    assert committed["state"] == "committed"
    return committed


@contextmanager
def launch(root, *, crash=False, web_auth=False):
    port = free_port()
    inherited = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(
            (
                "ALPHALAB_",
                "CONEXUS_",
                "RQ_",
                "OPENAI_",
                "OPENROUTER_",
                "BRAVE_",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
            )
        )
    }
    env = {
        **inherited,
        "ALPHALAB_RUNTIME_DIR": str(root),
        "ALPHALAB_APP_DATA_DIR": str(root / "app"),
        "ALPHALAB_CACHE_DIR": str(root / "cache"),
        "ALPHALAB_AGENT_MODE": "local",
        "ALPHALAB_WEB_AUTH_ENABLED": "1" if web_auth else "0",
        "ALPHALAB_WEB_USERNAME": LOGIN[0],
        "ALPHALAB_WEB_PASSWORD": LOGIN[1],
        "CONEXUS_MODEL_API_KEY": ENV_KEY,
        "CONEXUS_MODEL_BASE_URL": "http://127.0.0.1:1/v1",
        "CONEXUS_MODEL_ID": "fixture/ambient",
        "ALPHALAB_ENV_FILE": str(root / "absent-test.env"),
        "PYTHONPATH": os.pathsep.join(filter(None, (inherited.get("PYTHONPATH"), str(ROOT)))),
    }
    search_double = root / "search-double.mjs"
    search_double.write_text(
        """
const transport = globalThis.fetch
globalThis.fetch = (input, options) => {
  const url = new URL(input)
  if (url.protocol === 'http:' && url.hostname === '127.0.0.1') return transport(input, options)
  if (url.origin !== 'https://api.search.brave.com' || url.pathname !== '/res/v1/web/search') {
    throw new Error('Verification permits loopback provider traffic only')
  }
  if (new Headers(options.headers).get('X-Subscription-Token') !== EXPECTED) {
    return Promise.resolve(new Response(null, { status: 401 }))
  }
  return Promise.resolve(Response.json({
    web: { results: [{ title: 'Synthetic search hit', url: 'https://source.example/result' }] },
  }))
}
""".replace("EXPECTED", json.dumps(CANARIES[2])),
        encoding="utf-8",
    )
    env["NODE_OPTIONS"] = (
        inherited.get("NODE_OPTIONS", "") + " --import " + search_double.as_uri()
    ).strip()
    launcher = root / "verification-launcher.py"
    launcher.write_text(LAUNCH, encoding="utf-8")
    stop = root / "verification-stop"
    stop.unlink(missing_ok=True)
    with (root / "verification-api.log").open("a", encoding="utf-8") as log:
        child = subprocess.Popen(
            [sys.executable, "-B", str(launcher), str(port)],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}", auth=LOGIN, trust_env=False, timeout=10
            ) as client:
                deadline = time.monotonic() + 60
                observation = "no response"
                while time.monotonic() < deadline and child.poll() is None:
                    try:
                        health = client.get("/", timeout=5)
                        observation = f"HTTP {health.status_code}"
                        if health.status_code in {200, 307}:
                            break
                    except httpx.HTTPError as error:
                        observation = type(error).__name__
                    time.sleep(0.2)
                else:
                    pytest.fail(f"API did not start ({observation}, child exit {child.poll()}).")
                health = public(client.get("/api/health", timeout=15))
                assert health["configuration"]["backend"] == "sqlite"
                yield client
            stop.write_bytes(b"x" if crash else b"g")
            assert child.wait(timeout=35) == (23 if crash else 0)
        finally:
            if child.poll() is None:
                try:
                    stop.write_bytes(b"g")
                    child.wait(timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    child.kill()
                    child.wait(timeout=10)


def public(response, status=200):
    assert all(value not in response.text for value in (*CANARIES, ENV_KEY, LOGIN[1]))
    assert response.status_code == status, (response.request.url.path, response.status_code)
    return response.json()


def test_committed_sqlite_runs_real_conexus_with_research_approval_and_restart(tmp_path):
    root = tmp_path / "runtime"
    with model_endpoint() as (endpoint, turns):
        committed = activate(root, endpoint)
        model_path = "/api/model-providers"
        search_path = "/api/search-providers"
        api_run = "/api/conexus/runs"
        transfer_path = "/api/configuration-transfer"
        with launch(root) as client:
            status = public(client.get("/api/conexus/status"))
            assert status["available"] and status["mode"] == "local_harness"
            models = public(client.get(model_path))
            chosen = public(
                client.put(
                    model_path + "/selection",
                    json={
                        "kind": "profile",
                        "id": "inactive",
                        "expected_revision": models["revision"],
                    },
                )
            )
            assert chosen["active_id"] == "inactive" and chosen["revision"] != committed["revision"]
            search = public(client.post(search_path + "/test", json={"provider": "off"}))
            assert search["ok"] and search["results"] == []
            search = public(client.get(search_path))
            chosen_search = public(
                client.put(
                    search_path + "/selection",
                    json={
                        "kind": "profile",
                        "id": "search",
                        "expected_revision": search["revision"],
                    },
                )
            )
            assert chosen_search["active_id"] == "search"
            tested_search = public(
                client.post(
                    search_path + "/test",
                    json={
                        "id": "search",
                        "provider": "brave",
                    },
                )
            )
            assert tested_search == {"ok": True, "message": "Search responded successfully."}

            request = "Read the workspace and persist a synthetic integration report."
            created = public(
                client.post(
                    api_run,
                    json={
                        "exposureId": "alphalab-research-agent",
                        "input": {"request": request},
                        "conversation": {
                            "id": "sqlite-integration",
                            "title": "Synthetic integration",
                            "createdAt": "2026-09-10T00:00:00Z",
                            "messageId": "sqlite-integration-user",
                            "message": request,
                        },
                    },
                ),
                202,
            )
            assert "accessToken" not in created
            run = api_run + "/" + created["run"]["id"]
            pending = public(
                wait_for(
                    client,
                    run,
                    lambda r: bool(r.json().get("run", {}).get("pendingInteraction")),
                    timeout=90,
                )
            )["run"]["pendingInteraction"]
            assert len(turns) == 2 and "backtest.run" in pending["question"]
            answer = f"{run}/interactions/{pending['id']}/answer"
            public(client.post(answer, json={"answer": "Deny"}))
            finished = public(
                wait_for(
                    client,
                    run,
                    lambda r: (
                        r.json().get("run", {}).get("status")
                        in {"completed", "failed", "blocked", "cancelled"}
                    ),
                    timeout=90,
                )
            )["run"]
            assert finished["status"] == "completed" and finished["summary"] == SUMMARY
            assert finished["nodeChanges"]["created"]
            assert len(turns) == 4 and all(authorized for _, authorized in turns)
            assert {turn["model"] for turn, _ in turns} == {"provider/alternate"}
            messages = turns[-1][0]["messages"]
            outputs = "\n".join(str(m["content"]) for m in messages if m["role"] == "tool")
            assert "sdk-v1-default" in outputs and "did not authorize" in outputs
            assert "Host tool budget: 3/40" in json.dumps(messages)
            assert all(
                value not in json.dumps(messages) for value in (*CANARIES, ENV_KEY, LOGIN[1])
            )

            document = public(client.get(transfer_path + "/export", headers=TRANSFER))
            assert document["models"]["selection"] == {"kind": "profile", "id": "inactive"}
            original_name = document["models"]["profiles"][0]["name"]
            document["models"]["profiles"][0]["name"] = "Temporary portable rename"
            preview = public(
                client.post(
                    transfer_path + "/preview",
                    headers=TRANSFER,
                    json=options(document, services=["models"], action="retain"),
                )
            )
            publication = public(
                client.post(transfer_path + "/apply", headers=TRANSFER, json=apply_body(preview))
            )
            assert public(client.get(transfer_path + "/export", headers=TRANSFER)) == document
            rollback = public(
                client.post(
                    transfer_path + "/rollback/preview",
                    headers=TRANSFER,
                    json={
                        "operation": publication["operation"],
                        "credential_policy": options(
                            document, services=["models"], action="retain"
                        )["credential_policy"],
                    },
                )
            )
            undo = public(
                client.post(
                    transfer_path + "/rollback/apply", headers=TRANSFER, json=apply_body(rollback)
                )
            )
            assert undo["revision"] != publication["revision"]
            document["models"]["profiles"][0]["name"] = original_name
            assert public(client.get(transfer_path + "/export", headers=TRANSFER)) == document

            active = public(client.get(model_path))
            unselected = public(
                client.put(
                    model_path + "/selection",
                    json={
                        "kind": "none",
                        "expected_revision": active["revision"],
                    },
                )
            )
            assert unselected["selection"]["kind"] == "none"
            assert public(client.get("/api/conexus/status"))["available"] is False
            public(client.post(api_run, json={"input": {"request": "Must not use fallback."}}), 503)
            assert len(turns) == 4
        assert not (root / "conexus/project/host.lock").exists()
        with launch(root, crash=True) as client:
            assert public(client.get(model_path))["selection"]["kind"] == "none"
            workspace = public(client.get("/api/conexus/workspace"))["workspace"]
            assert any(row["values"].get("content") == REPORT for row in workspace["nodes"])
            assert public(client.get(run))["run"]["status"] == "completed"
        # A forced parent exit leaves Node responsible for releasing its own
        # Host lock. Wait for that bounded cleanup before requesting a restart.
        lock = root / "conexus/project/host.lock"
        deadline = time.monotonic() + 20
        while lock.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not lock.exists()
        with launch(root, web_auth=True) as client:
            assert public(client.get(model_path))["selection"]["kind"] == "none"
            assert public(client.get(run))["run"]["status"] == "completed"
            public(client.get(transfer_path + "/export", headers=TRANSFER))
            public(
                client.get(transfer_path + "/export", headers={**TRANSFER, "Origin": "null"}), 403
            )
            client.auth = None
            public(client.get(transfer_path + "/export", headers=TRANSFER), 401)
        assert all(
            value not in (root / "verification-api.log").read_text(encoding="utf-8")
            for value in (*CANARIES, ENV_KEY, LOGIN[1])
        )


def test_committed_sqlite_managed_api_starts_rqdata_connection_worker(tmp_path):
    root = tmp_path / "runtime"
    with model_endpoint() as (endpoint, turns):
        activate(root, endpoint)
        with launch(root) as client:
            rq = public(
                client.post(
                    "/api/data-sync/connection-test",
                    json={"template_id": "rq.a_share_daily"},
                    timeout=45,
                )
            )
            assert rq["connected"] and not turns
        assert all(
            value not in (root / "verification-api.log").read_text(encoding="utf-8")
            for value in (*CANARIES, ENV_KEY, LOGIN[1])
        )
