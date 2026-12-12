"""Tests for live-loop turn exhaustion, output truncation, retries, malformed tool JSON, and API errors."""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from apps.api.services.comparison import ComparisonRunner, Config, Limits, create_adapter


@contextmanager
def _mock_openai_server(responder):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length))
            status_code, body_obj = responder(payload)
            raw = body_obj if isinstance(body_obj, bytes) else json.dumps(body_obj).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        profile = {
            "id": "mock-deepseek",
            "name": "Mock DeepSeek",
            "base_url": f"http://127.0.0.1:{server.server_address[1]}/v1",
            "model": "deepseek-chat",
            "api_key": "sk-mock-secret",
        }
        yield profile
    finally:
        server.shutdown()
        server.server_close()


def test_live_loop_turn_exhaustion_and_length_cap_fail_as_limit_exceeded(tmp_path):
    def always_tool_call(_payload):
        return (
            200,
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-loop",
                                    "type": "function",
                                    "function": {
                                        "name": "alphalab_project_run",
                                        "arguments": json.dumps({"command": "data.status", "args": {}}),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    with _mock_openai_server(always_tool_call) as profile:
        recs = ComparisonRunner().run(
            [Config.B],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            limits=Limits(time_s=30, max_tool_calls=10),
            adapters={Config.B: create_adapter(Config.B, max_tokens=64, max_live_turns=2)},
            artifact_dir=str(tmp_path),
            model_profile=profile,
        )
    rec = recs[0]
    assert rec.execution["status"] == "failed"
    assert rec.execution["terminal_outcome"] == "limit_exceeded"
    assert rec.results["errors"][0]["code"] == "LIMIT_EXCEEDED"
    assert rec.conditions["limits"]["max_output_tokens"] == 64
    assert rec.conditions["limits"]["max_live_turns"] == 2

    def length_truncated(_payload):
        return (
            200,
            {
                "choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": "cut off"}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 64, "total_tokens": 84},
            },
        )

    with _mock_openai_server(length_truncated) as profile:
        recs = ComparisonRunner().run(
            [Config.A],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            adapters={Config.A: create_adapter(Config.A, max_tokens=64, max_live_turns=2)},
            model_profile=profile,
        )
    assert recs[0].execution["status"] == "failed"
    assert recs[0].execution["terminal_outcome"] == "limit_exceeded"
    assert recs[0].results["errors"][0]["code"] == "LIMIT_EXCEEDED"


def test_live_loop_malformed_tool_arguments_recovers_on_next_turn():
    calls = {"n": 0}

    def bad_then_good(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            return (
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "bad-call-1",
                                        "type": "function",
                                        "function": {"name": "alphalab_project_run", "arguments": "{not valid json"},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )
        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
        assert tool_msgs and "INVALID_TOOL_ARGUMENTS" in tool_msgs[0]["content"]
        return (
            200,
            {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Recovered cleanly."}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38},
            },
        )

    with _mock_openai_server(bad_then_good) as profile:
        recs = ComparisonRunner().run(
            [Config.B],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            adapters={Config.B: create_adapter(Config.B, max_tokens=64, max_live_turns=3)},
            model_profile=profile,
        )
    rec = recs[0]
    assert rec.execution["status"] == "completed"
    assert any(ev.get("type") == "tool.argument_error" for ev in rec.execution["events"])


def test_live_loop_retries_transient_503_and_classifies_non_limit_api_errors():
    attempts = {"n": 0}

    def flaky_503(_payload):
        attempts["n"] += 1
        if attempts["n"] in (1, 2):
            return 503, {"error": "temporarily overloaded"}
        return (
            200,
            {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Done."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    with _mock_openai_server(flaky_503) as profile:
        fail_recs = ComparisonRunner().run(
            [Config.A],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            adapters={Config.A: create_adapter(Config.A)},
            model_profile=profile,
        )
        assert fail_recs[0].execution["status"] == "failed"
        assert fail_recs[0].results["errors"][0]["code"] == "INFRA_ERROR"
        assert fail_recs[0].results["infrastructure_failure"] is True

        ok_recs = ComparisonRunner().run(
            [Config.A],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            limits=Limits(max_attempts=2),
            adapters={Config.A: create_adapter(Config.A)},
            model_profile=profile,
        )
        assert ok_recs[0].execution["status"] == "completed"
        assert ok_recs[0].results["retries"] == 1
        assert ok_recs[0].execution["attempts"] == 2

    with _mock_openai_server(
        lambda _p: (200, {"choices": [{"finish_reason": "content_filter", "message": {"role": "assistant", "content": ""}}]})
    ) as profile:
        recs = ComparisonRunner().run(
            [Config.A],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            adapters={Config.A: create_adapter(Config.A)},
            model_profile=profile,
        )
        assert recs[0].execution["status"] == "failed"
        assert recs[0].execution["terminal_outcome"] == "content_filtered"
        assert recs[0].results["errors"][0]["code"] == "INFRA_ERROR"

    with _mock_openai_server(lambda _p: (200, b"not-json")) as profile:
        recs = ComparisonRunner().run(
            [Config.A],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            adapters={Config.A: create_adapter(Config.A)},
            model_profile=profile,
        )
        assert recs[0].execution["status"] == "failed"
        assert recs[0].results["errors"][0]["code"] == "INFRA_ERROR"

    def slow_api(_payload):
        time.sleep(0.5)
        return 200, {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "late"}}]}

    with _mock_openai_server(slow_api) as profile:
        recs = ComparisonRunner().run(
            [Config.A],
            task_subset=["data-coverage-gap-scope"],
            use_doubles=False,
            budget_opt_in=True,
            total_budget_usd=0.2,
            limits=Limits(time_s=0.15),
            adapters={Config.A: create_adapter(Config.A)},
            model_profile=profile,
        )
        assert recs[0].execution["status"] == "timeout"
        assert recs[0].results["errors"][0]["code"] == "TIMEOUT"
