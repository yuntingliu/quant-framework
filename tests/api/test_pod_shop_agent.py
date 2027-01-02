"""Run the Pod Shop demo through the real local agent host with a scripted model."""

from __future__ import annotations

from pathlib import Path

import pytest

from examples.pod_shop import agent_demo

ROOT = Path(__file__).resolve().parents[2]
NEEDS_HOST = pytest.mark.skipif(
    not (ROOT / "build/conexus/node_modules/.package-lock.json").is_file(),
    reason="Build the pinned Conexus runtime to run the local agent test.")


@pytest.fixture(autouse=True)
def restore_environment(monkeypatch, tmp_path):
    for name in ("ALPHALAB_RUNTIME_DIR", "ALPHALAB_APP_DATA_DIR", "ALPHALAB_AGENT_MODE",
                 "CONEXUS_MODEL_API_KEY", "CONEXUS_MODEL_ID", "CONEXUS_MODEL_BASE_URL"):
        monkeypatch.setenv(name, "")  # restore whatever run() changes
    monkeypatch.setattr("alphalab.local_agent.RUNTIME_DIR", tmp_path)


@NEEDS_HOST
def test_agent_cannot_hire_a_copycat(tmp_path):
    trace = agent_demo.run(tmp_path)
    assert trace["status"] == "completed" and trace["model_is_scripted"]
    # Creating a project and running its code each needed the user's approval.
    assert len(trace["approvals"]) == 4
    report = trace["reports"][0]
    assert "Bargain hunter: reject" in report and "not a copycat" in report
    assert "Low debt: waiting list" in report and "Neither gets money" in report


@NEEDS_HOST
def test_nothing_runs_when_the_user_says_no(tmp_path):
    trace = agent_demo.run(tmp_path, approve=False, wait=60)
    assert {item["answer"] for item in trace["approvals"]} == {"Deny"}
    assert not trace["reports"]


class FundBuilder(agent_demo.ScriptedModel):
    """Build a fund, then write down what the tool returned."""

    def next_call(self, messages):
        self.calls += 1
        if self.calls == 1:
            return self.invoke(agent_demo.RUN_NODE, "fund.build",
                               {"strategy_ids": ["sdk-v1-default", "ready:value"],
                                "start": "2024-01-02", "end": "2024-06-28"},
                               confirm_python_execution=True)
        if self.calls == 2:
            last = agent_demo.tool_results(messages)[-1]
            return "create", {"nodes": [{
                "type": "note", "label": "My fund", "description": "AlphaLab quantitative report",
                "content": f"{agent_demo.find(last, 'separate_bets')} separate bets"}]}
        if self.calls == 3:
            return "edit", {"operations": [{
                "kind": "patch", "node_id": "alphalab-workspace-commands-v1",
                "set": {"data": {"version": 1, "requestId": "my-fund", "commands": []}}}]}
        return "complete", {"status": "done", "summary": "Fund built."}


@NEEDS_HOST
def test_agent_builds_a_fund_after_one_approval(tmp_path):
    trace = agent_demo.run(tmp_path, script=FundBuilder())
    assert trace["status"] == "completed" and len(trace["approvals"]) == 1
    bets = float(trace["reports"][0].split()[0])
    assert 1 <= bets <= 2.5
