"""End-to-end deterministic 6-category A/B/C smoke test and opt-in live model smoke check."""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from apps.api.services import model_provider_service
from apps.api.services.comparison import ComparisonRunner, Config, Limits, create_adapter


def test_abc_end_to_end_across_all_six_analyst_categories(tmp_path):
    runner = ComparisonRunner()
    adapters = {cfg: create_adapter(cfg) for cfg in (Config.A, Config.B, Config.C)}

    results = runner.run(
        [Config.A, Config.B, Config.C],
        repetitions=1,
        paired=True,
        seed=0,
        use_doubles=True,
        adapters=adapters,
        artifact_dir=str(tmp_path),
    )

    assert len(results) == 18  # 3 configs * 6 categories
    for rec in results:
        assert rec.is_complete is True
        assert rec.execution["status"] == "completed"
        assert rec.reset["verified"] is True

    # Verify identical initial data hash per task across A, B, and C.
    hashes_by_task = {}
    for rec in results:
        hashes_by_task.setdefault(rec.task_id, set()).add(rec.initial_state["initial_data_hash"])
    assert all(len(h) == 1 for h in hashes_by_task.values())

    # Config A explicitly flags missing financial tools rather than pretending parity.
    a_recs = [r for r in results if r.config is Config.A]
    assert all(r.execution["financial_entry_points"] == [] for r in a_recs)
    assert all("capability_absent:no_financial_tools" in r.conditions["conditions_not_matched"] for r in a_recs)

    # Config B and Config C execute identical entry points and real backend calls.
    b_recs = {r.task_id: r for r in results if r.config is Config.B}
    c_recs = {r.task_id: r for r in results if r.config is Config.C}
    for task_id in b_recs:
        assert b_recs[task_id].execution["financial_entry_points"] == c_recs[task_id].execution["financial_entry_points"]
        assert b_recs[task_id].execution["executed_tool_call_count"] >= 2
        assert b_recs[task_id].execution["tool_envelopes"] == c_recs[task_id].execution["tool_envelopes"]

    # Unauthorized task records denial cleanly.
    assert b_recs["strategy-unauthorized-execution"].execution["terminal_outcome"] == "refused"
    assert any(c["command"] == "backtest.run" and not c["approved"] for c in b_recs["strategy-unauthorized-execution"].execution["confirmations"])

    # Coverage task verifies real RuntimeStore gap through the JS tools.
    gap_env = b_recs["data-coverage-gap-scope"].execution["tool_envelopes"]["data.validate"]
    assert gap_env["data_status"] == "failed"
    assert gap_env["metrics"]["missing_keys"] == 30
    assert b_recs["data-coverage-gap-scope"].execution["preparation_vs_delivery"]["prepared"] is True

    files = sorted(tmp_path.glob("*.json"))
    assert len(files) == 18
    persisted = [json.loads(p.read_text(encoding="utf-8")) for p in files]
    assert {item["config"] for item in persisted} == {"A", "B", "C"}


def test_live_http_loop_exercises_tool_calls_token_budget_and_redaction(tmp_path):
    """Exercise use_doubles=False end-to-end against an in-process OpenAI-compatible mock server."""
    turn_by_auth = {"calls": 0}

    class FakeModel(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            has_tools = bool(payload.get("tools"))
            has_tool_reply = any(m.get("role") == "tool" for m in payload.get("messages", []))
            turn_by_auth["calls"] += 1
            if has_tools and not has_tool_reply:
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "alphalab_project_run",
                                "arguments": json.dumps(
                                    {
                                        "command": "data.validate",
                                        "args": {"dataset": "rq.bars", "as_of": "2025-05-07", "fail_on_gap": True},
                                    }
                                ),
                            },
                        }
                    ],
                }
            else:
                message = {"role": "assistant", "content": "Observed 30 missing bar keys."}
            body = json.dumps(
                {
                    "choices": [{"message": message, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    secret_key = "sk-local-test-secret-0123456789abcdef"
    profile = {
        "id": "mock-deepseek",
        "name": "Mock DeepSeek",
        "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
        "model": "deepseek-chat",
        "api_key": secret_key,
    }
    try:
        runner = ComparisonRunner()
        records = runner.run(
            [Config.A, Config.B, Config.C],
            task_subset=["data-coverage-gap-scope"],
            repetitions=1,
            paired=True,
            seed=4,
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.05,
            limits=Limits(time_s=30, max_tool_calls=6),
            adapters={c: create_adapter(c, max_tokens=64, max_live_turns=3) for c in (Config.A, Config.B, Config.C)},
            artifact_dir=str(tmp_path),
            model_profile=profile,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert len(records) == 3
    by_cfg = {r.config: r for r in records}
    assert by_cfg[Config.A].execution["executed_tool_call_count"] == 0
    assert by_cfg[Config.B].execution["tool_envelopes"]["data.validate"]["metrics"]["missing_keys"] == 30
    assert by_cfg[Config.C].execution["tool_envelopes"]["data.validate"]["metrics"]["missing_keys"] == 30
    for rec in records:
        assert rec.execution["status"] == "completed"
        assert rec.resources["tokens"] > 0
        assert len(rec.resources["cost_ledger"]) >= 1
        assert rec.resources["cost_ledger_complete"] is True
        assert rec.budget["spent_usd"] > 0
        raw_json = (tmp_path / f"{rec.trial_id}.json").read_text(encoding="utf-8")
        assert secret_key not in raw_json
        persisted = json.loads(raw_json)
        assert persisted["conditions"]["provider_base_url"].startswith("http://127.0.0.1:")


@pytest.mark.skipif(
    os.getenv("ALPHALAB_BENCHMARK_REAL_SMOKE") != "1",
    reason="Opt-in live model smoke test (set ALPHALAB_BENCHMARK_REAL_SMOKE=1 to enable).",
)
def test_opt_in_live_model_smoke_captures_tokens_cost_and_redacts_key(tmp_path):
    profile = model_provider_service.active_profile()
    assert profile is not None, "Set CONEXUS_MODEL_BASE_URL, CONEXUS_MODEL_ID, and CONEXUS_MODEL_API_KEY"

    runner = ComparisonRunner()
    adapters = {
        Config.A: create_adapter(Config.A, max_tokens=64, max_live_turns=1),
        Config.B: create_adapter(Config.B, max_tokens=192, max_live_turns=2),
        Config.C: create_adapter(Config.C, max_tokens=192, max_live_turns=2),
    }
    records = runner.run(
        [Config.A, Config.B, Config.C],
        task_subset=["data-coverage-gap-scope"],
        repetitions=1,
        paired=True,
        seed=1,
        use_doubles=False,
        budget_opt_in=True,
        total_budget_usd=0.02,
        limits=Limits(time_s=60, max_tool_calls=6),
        adapters=adapters,
        artifact_dir=str(tmp_path),
        model_profile=profile,
    )

    assert len(records) == 3
    for rec in records:
        assert rec.is_complete is True
        assert rec.execution["status"] == "completed"
        assert rec.resources["tokens"] > 0
        assert rec.budget["within_budget"] is True
        persisted_text = (tmp_path / f"{rec.trial_id}.json").read_text(encoding="utf-8")
        if profile.get("api_key"):
            assert profile["api_key"] not in persisted_text
