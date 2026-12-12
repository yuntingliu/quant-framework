"""Tests for ToolBridge per-tool timeoutMs resolution and subprocess TimeoutExpired classification."""
from __future__ import annotations

import json
import subprocess

import pytest

from apps.api.services.comparison import Adapter, ComparisonRunner, Config, TaskLoader, ToolBridge
from apps.api.services.comparison.adapters import tools_dir


def _run_one(adapter: Adapter):
    records = ComparisonRunner().run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        repetitions=1,
        use_doubles=True,
        adapters={Config.A: adapter},
    )
    assert len(records) == 1
    return records[0]


def test_tool_bridge_uses_tool_timeout_ms_and_classifies_timeout_expired(monkeypatch):
    task = TaskLoader().load_subset(["data-coverage-gap-scope"])[0]
    bridge = ToolBridge(tools_dir(), "http://127.0.0.1:1", task)
    assert bridge._tool_timeout_s("Project-Run.tool.json") == pytest.approx(45.0)
    assert bridge._tool_timeout_s("Project-Files.tool.json") == pytest.approx(240.0)

    seen_timeouts = []

    def fake_run(cmd, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(subprocess, "run", fake_run)

    class SlowToolAdapter(Adapter):
        def setup(self, task, limits, initial_state, use_doubles):
            pass

        def run(self, task, limits, budget_guard):
            b = ToolBridge(tools_dir(), "http://127.0.0.1:1", task)
            yield from b.dispatch_batch([{"tool": "alphalab_project_run", "input": {"command": "data.status", "args": {}}}], budget_guard)

        def stop(self):
            pass

        def get_capabilities(self):
            return {"has_financial_tools": True}

        def get_financial_entry_points(self):
            return []

    rec = _run_one(SlowToolAdapter())
    assert seen_timeouts and seen_timeouts[0] == pytest.approx(45.0)
    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["code"] == "TIMEOUT"
    assert rec.results["failure_kind"] == "timeout"


def test_real_sleeping_node_tool_timeout_maps_to_timeout_status(tmp_path):
    tool_spec = {
        "toolName": "slow_sleep",
        "timeoutMs": 150,
        "code": "async function run(){ const until = Date.now() + 2000; while (Date.now() < until) {} return {status:'succeeded'}; }",
    }
    (tmp_path / "Slow-Sleep.tool.json").write_text(json.dumps(tool_spec), encoding="utf-8")

    class SleepingNodeAdapter(Adapter):
        def setup(self, task, limits, initial_state, use_doubles):
            pass

        def run(self, task, limits, budget_guard):
            bridge = ToolBridge(tmp_path, "http://127.0.0.1:1", task)
            env = bridge._invoke_node_tool("Slow-Sleep.tool.json", {"command": "data.status"})
            yield {"type": "tool.executed", "envelope": env}

        def stop(self):
            pass

        def get_capabilities(self):
            return {"has_financial_tools": True}

        def get_financial_entry_points(self):
            return []

    rec = _run_one(SleepingNodeAdapter())
    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["code"] == "TIMEOUT"
    assert rec.results["failure_kind"] == "timeout"
