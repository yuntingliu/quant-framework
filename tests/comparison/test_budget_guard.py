"""Tests for real-run opt-in, cost budget enforcement, and parallel batch tool-call limits."""
from __future__ import annotations

import pytest

from apps.api.services.comparison import (
    Adapter,
    BudgetGuard,
    ComparisonRunner,
    Config,
    Limits,
    ResetManager,
    TaskLoader,
    ToolBridge,
    ToolBudgetExceeded,
)
from apps.api.services.comparison.adapters import tools_dir


class SpendingAdapter(Adapter):
    def __init__(self, cost_usd):
        self.cost_usd = cost_usd

    def setup(self, task, limits, initial_state, use_doubles):
        pass

    def run(self, task, limits, budget_guard):
        yield {"type": "start"}
        budget_guard.add_cost(self.cost_usd)
        yield {"type": "done"}

    def stop(self):
        pass

    def get_capabilities(self):
        return {"has_financial_tools": False}

    def get_financial_entry_points(self):
        return []


def run_one(adapter=None, **kwargs):
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        repetitions=1,
        use_doubles=kwargs.pop("use_doubles", True),
        adapters=None if adapter is None else {Config.A: adapter},
        **kwargs,
    )
    assert len(records) == 1
    return records[0]


def test_budget_guard_blocks_real_runs_without_opt_in():
    rec = run_one(use_doubles=False, budget_opt_in=False, total_budget_usd=10.0)
    assert rec.execution["status"] == "failed"
    assert rec.results["errors"][0]["code"] == "BUDGET_OR_OPTIN"
    assert rec.results["errors"][0]["summary"] == "Real runs require explicit opt-in"
    assert rec.budget["enabled"] is True


def test_budget_guard_blocks_real_runs_without_a_stated_budget():
    rec = run_one(use_doubles=False, budget_opt_in=True, total_budget_usd=None)
    assert rec.execution["status"] == "failed"
    assert rec.results["errors"][0]["summary"] == "Real runs require a stated budget"


def test_opted_in_run_with_budget_completes(make_adapter):
    rec = run_one(make_adapter(events=[{"type": "start"}]), use_doubles=False, budget_opt_in=True, total_budget_usd=1.0)
    assert rec.execution["status"] == "completed"
    assert rec.budget == {"enabled": True, "opt_in": True, "total_budget_usd": 1.0, "spent_usd": 0.0, "within_budget": True}


def test_doubles_run_is_free_and_needs_no_opt_in(make_adapter):
    rec = run_one(make_adapter(events=[{"type": "start"}]))
    assert rec.execution["status"] == "completed"
    assert rec.budget["enabled"] is False
    assert rec.budget["total_budget_usd"] is None


def test_spending_over_the_budget_fails_the_trial():
    rec = run_one(SpendingAdapter(cost_usd=2.0), use_doubles=False, budget_opt_in=True, total_budget_usd=1.0)
    assert rec.execution["status"] == "failed"
    assert rec.results["errors"][0] == {"code": "BUDGET_EXCEEDED", "summary": "Budget exceeded"}
    assert rec.budget["spent_usd"] == pytest.approx(2.0)
    assert rec.budget["within_budget"] is False


def test_event_cost_is_tracked_against_the_budget(make_adapter):
    adapter = make_adapter(events=[{"type": "usage", "cost_usd": 0.25}, {"type": "usage", "cost_usd": 0.25}])
    rec = run_one(adapter, use_doubles=False, budget_opt_in=True, total_budget_usd=1.0, limits=Limits(cost_usd=1.0))
    assert rec.execution["status"] == "completed"
    assert rec.budget["spent_usd"] == pytest.approx(0.5)
    assert rec.budget["within_budget"] is True


def test_budget_guard_rejects_cost_overrun():
    guard = BudgetGuard(total_budget_usd=1.0, opt_in=True, use_doubles=False)
    guard.add_cost(0.4)
    guard.add_cost(0.4)
    with pytest.raises(RuntimeError, match="Budget exceeded"):
        guard.add_cost(0.4)


def test_parallel_batch_overrun_rejects_whole_batch_and_counts_attempted():
    task = TaskLoader().load_subset(["data-coverage-gap-scope"])[0]
    guard = BudgetGuard(max_tool_calls=2)
    reset_mgr = ResetManager()
    try:
        reset_mgr.create_isolated_env(task)
        bridge = ToolBridge(tools_dir(), "http://127.0.0.1:1", task)
        batch = [{"tool": "alphalab_project_run", "input": {"command": "data.status", "args": {}}} for _ in range(3)]
        events = []
        with pytest.raises(ToolBudgetExceeded):
            for ev in bridge.dispatch_batch(batch, guard):
                events.append(ev)
        assert guard.attempted_tool_calls == 3
        assert guard.executed_tool_calls == 0
        assert [e["type"] for e in events] == ["tool.proposed"]
    finally:
        reset_mgr.cleanup()


def test_runner_records_batch_overrun_as_limit_exceeded():
    class BatchOverrunAdapter(Adapter):
        def setup(self, task, limits, initial_state, use_doubles):
            pass

        def run(self, task, limits, budget_guard):
            yield {"type": "tool.proposed", "calls": [{"command": "data.status"}] * 3}
            budget_guard.propose_batch(3)

        def stop(self):
            pass

        def get_capabilities(self):
            return {"has_financial_tools": True}

        def get_financial_entry_points(self):
            return []

    rec = run_one(BatchOverrunAdapter(), limits=Limits(max_tool_calls=2))
    assert rec.execution["status"] == "failed"
    assert rec.results["errors"][0]["code"] == "LIMIT_EXCEEDED"
    assert rec.execution["attempted_tool_call_count"] == 3
    assert rec.execution["executed_tool_call_count"] == 0
    assert rec.is_complete is True


def test_total_budget_accumulates_across_trials_and_stops_scheduling():
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        repetitions=3,
        interleave=False,
        use_doubles=False,
        budget_opt_in=True,
        total_budget_usd=1.0,
        limits=Limits(cost_usd=1.0),
        adapters={Config.A: SpendingAdapter(cost_usd=0.6)},
    )
    assert len(records) == 2
    assert records[0].execution["status"] == "completed"
    assert records[0].budget["spent_usd"] == pytest.approx(0.6)
    assert records[0].budget["within_budget"] is True
    assert records[1].execution["status"] == "failed"
    assert records[1].results["errors"][0]["code"] == "BUDGET_EXCEEDED"
    assert records[1].budget["spent_usd"] == pytest.approx(1.2)
    assert records[1].budget["within_budget"] is False


def test_exact_total_budget_exhaustion_stops_subsequent_trials():
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        repetitions=3,
        interleave=False,
        use_doubles=False,
        budget_opt_in=True,
        total_budget_usd=1.0,
        limits=Limits(cost_usd=1.0),
        adapters={Config.A: SpendingAdapter(cost_usd=0.5)},
    )
    assert len(records) == 2
    assert all(r.execution["status"] == "completed" for r in records)
    assert records[1].budget["spent_usd"] == pytest.approx(1.0)
    assert records[1].budget["within_budget"] is True


def test_event_only_cost_overrun_fails_trial_with_budget_exceeded(make_adapter):
    adapter = make_adapter(events=[{"type": "usage", "cost_usd": 1.25}])
    rec = run_one(adapter, use_doubles=False, budget_opt_in=True, total_budget_usd=1.0)
    assert rec.execution["status"] == "failed"
    assert rec.results["errors"][0]["code"] == "BUDGET_EXCEEDED"
    assert rec.budget["spent_usd"] == pytest.approx(1.25)
    assert rec.budget["within_budget"] is False


def test_precharged_event_cost_is_not_double_counted():
    class PreChargedAdapter(Adapter):
        def setup(self, task, limits, initial_state, use_doubles):
            pass

        def run(self, task, limits, budget_guard):
            budget_guard.add_cost(0.4)
            yield {"type": "opencode.llm_turn", "turn": 0, "cost_usd": 0.4, "budget_charged": True}

        def stop(self):
            pass

        def get_capabilities(self):
            return {"has_financial_tools": False}

        def get_financial_entry_points(self):
            return []

    rec = run_one(PreChargedAdapter(), use_doubles=False, budget_opt_in=True, total_budget_usd=0.5)
    assert rec.execution["status"] == "completed"
    assert rec.resources["cost_usd"] == pytest.approx(0.4)
    assert rec.budget["spent_usd"] == pytest.approx(0.4)
    assert rec.budget["within_budget"] is True


def test_task_budget_cost_and_attempts_are_inherited_and_enforced(make_adapter):
    # Built-in task declares max_model_cost_usd=0.4 and max_attempts=1.
    rec_cost = run_one(SpendingAdapter(cost_usd=0.45), use_doubles=False, budget_opt_in=True, total_budget_usd=5.0)
    assert rec_cost.conditions["limits"]["cost_usd"] == pytest.approx(0.4)
    assert rec_cost.conditions["limits"]["max_attempts"] == 1
    assert rec_cost.execution["status"] == "failed"
    assert rec_cost.results["errors"][0]["code"] == "LIMIT_EXCEEDED"

    rec_event_cost = run_one(
        make_adapter(events=[{"type": "usage", "cost_usd": 0.45}]),
        use_doubles=False,
        budget_opt_in=True,
        total_budget_usd=5.0,
    )
    assert rec_event_cost.execution["status"] == "failed"
    assert rec_event_cost.results["errors"][0]["code"] == "LIMIT_EXCEEDED"

    rec_retry = run_one(make_adapter(events=[{"type": "retry"}]))
    assert rec_retry.execution["status"] == "failed"
    assert rec_retry.execution["attempts"] == 2
    assert rec_retry.results["errors"][0]["code"] == "LIMIT_EXCEEDED"


def test_limits_override_task_max_attempts(make_adapter):
    ok_rec = run_one(make_adapter(events=[{"type": "retry"}]), limits=Limits(max_attempts=2))
    assert ok_rec.execution["status"] == "completed"
    assert ok_rec.execution["attempts"] == 2
    assert ok_rec.conditions["limits"]["max_attempts"] == 2

    fail_rec = run_one(make_adapter(events=[{"type": "retry"}, {"type": "retry"}]), limits=Limits(max_attempts=2))
    assert fail_rec.execution["status"] == "failed"
    assert fail_rec.execution["attempts"] == 3
    assert fail_rec.results["errors"][0]["code"] == "LIMIT_EXCEEDED"
