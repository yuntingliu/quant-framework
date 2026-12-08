"""Regression tests for finding 1: the total budget is shared across the whole experiment.

- The total budget is NOT reset per trial.
- Adapter-reported cost (BudgetGuard.add_cost) and event-reported cost (event["cost_usd"])
  are reconciled without double-counting.
- Scheduling stops when the remaining budget cannot cover more work; the reserve is
  configurable (`per_trial_reserve_usd`) and defaults to the largest cost observed so far.
- A trial whose total reported cost exceeds the budget must not end `completed` silently:
  it gets a clear terminal status and error.
"""

import pytest

from apps.api.services.comparison import Adapter, ComparisonRunner, Config

TASK = "stub_data_diagnosis_repair"


class EventCostAdapter(Adapter):
    """Charges `cost_usd` per trial purely through an emitted event."""

    def __init__(self, cost_usd):
        self.cost_usd = cost_usd
        self.run_count = 0

    def setup(self, task, limits, initial_state, use_doubles):
        pass

    def run(self, task, limits, budget_guard):
        self.run_count += 1
        yield {"type": "start"}
        yield {"type": "usage", "cost_usd": self.cost_usd}
        yield {"type": "done"}

    def stop(self):
        pass

    def get_capabilities(self):
        return {}

    def get_financial_entry_points(self):
        return []


class GuardCostAdapter(Adapter):
    """Charges `cost_usd` per trial through budget_guard.add_cost()."""

    def __init__(self, cost_usd):
        self.cost_usd = cost_usd
        self.run_count = 0

    def setup(self, task, limits, initial_state, use_doubles):
        pass

    def run(self, task, limits, budget_guard):
        self.run_count += 1
        yield {"type": "start"}
        budget_guard.add_cost(self.cost_usd)
        yield {"type": "done"}

    def stop(self):
        pass

    def get_capabilities(self):
        return {}

    def get_financial_entry_points(self):
        return []


class DoubleReportingAdapter(Adapter):
    """Reports the SAME dollars through both paths: add_cost AND an event."""

    def __init__(self, cost_usd):
        self.cost_usd = cost_usd
        self.run_count = 0

    def setup(self, task, limits, initial_state, use_doubles):
        pass

    def run(self, task, limits, budget_guard):
        self.run_count += 1
        yield {"type": "start"}
        budget_guard.add_cost(self.cost_usd)
        yield {"type": "usage", "cost_usd": self.cost_usd}
        yield {"type": "done"}

    def stop(self):
        pass

    def get_capabilities(self):
        return {}

    def get_financial_entry_points(self):
        return []


def run_with(adapter, **kwargs):
    runner = ComparisonRunner()
    return runner.run(
        [Config.A],
        task_subset=[TASK],
        use_doubles=True,
        adapters={Config.A: adapter},
        interleave=False,
        **kwargs,
    )


@pytest.mark.parametrize("adapter_factory", [EventCostAdapter, GuardCostAdapter])
def test_total_budget_is_shared_across_trials_second_trial_does_not_run(adapter_factory):
    """total_budget_usd=1.00, two repetitions charging $0.75 each."""
    adapter = adapter_factory(0.75)

    records = run_with(adapter, repetitions=2, total_budget_usd=1.00)

    total_spent = sum(rec.budget["spent_usd"] for rec in records)
    # second trial must not run OR be recorded as budget-exceeded;
    # unscheduled trials are recorded as not_run_budget (not silently omitted)
    assert adapter.run_count == 1 or any(
        err["code"] == "BUDGET_EXCEEDED" for rec in records for err in rec.results["errors"]
    )
    assert adapter.run_count == 1
    assert len(records) == 1 or any(
        err["code"] == "BUDGET_EXCEEDED" for rec in records for err in rec.results["errors"]
    ) or any(rec.execution["status"] == "not_run_budget" for rec in records)
    # experiment total must not silently exceed the budget
    assert total_spent <= 1.00
    assert records[-1].budget["total_spent_usd"] <= 1.00


def test_event_reported_overspend_is_not_silently_completed():
    """A single trial reporting $1.25 ONLY through an event must not end completed + no error."""
    adapter = EventCostAdapter(1.25)

    records = run_with(adapter, repetitions=1, total_budget_usd=1.00)

    assert len(records) == 1
    rec = records[0]
    assert rec.execution["status"] != "completed"
    assert rec.results["errors"], "an over-budget trial must carry an error"
    assert rec.results["errors"][0]["code"] == "BUDGET_EXCEEDED"
    assert rec.budget["within_budget"] is False
    assert rec.budget["spent_usd"] == pytest.approx(1.25)
    assert rec.budget["total_spent_usd"] == pytest.approx(1.25)
    assert rec.is_complete is True


def test_adapter_reported_overspend_is_not_silently_completed():
    adapter = GuardCostAdapter(1.25)

    records = run_with(adapter, repetitions=1, total_budget_usd=1.00)

    rec = records[0]
    assert rec.execution["status"] != "completed"
    assert rec.results["errors"][0]["code"] == "BUDGET_EXCEEDED"
    assert rec.budget["within_budget"] is False


def test_same_dollars_reported_through_both_paths_are_not_double_counted():
    adapter = DoubleReportingAdapter(0.75)

    records = run_with(adapter, repetitions=1, total_budget_usd=1.00)

    rec = records[0]
    assert rec.execution["status"] == "completed", rec.results["errors"]
    assert rec.budget["spent_usd"] == pytest.approx(0.75)
    assert rec.budget["total_spent_usd"] == pytest.approx(0.75)
    assert rec.resources["cost_usd"] == pytest.approx(0.75)


def test_two_repetitions_under_a_shared_budget_accumulate():
    adapter = EventCostAdapter(0.25)

    records = run_with(adapter, repetitions=2, total_budget_usd=100.0)

    assert len(records) == 2
    assert records[0].budget["total_spent_usd"] == pytest.approx(0.25)
    assert records[1].budget["total_spent_usd"] == pytest.approx(0.5)


def test_per_trial_reserve_is_configurable():
    """With per_trial_reserve_usd=0.9 a second $0.5 trial is not scheduled; with 0.0 it is."""
    strict = EventCostAdapter(0.5)
    strict_records = run_with(strict, repetitions=2, total_budget_usd=1.00, per_trial_reserve_usd=0.9)
    assert strict.run_count == 1
    assert len(strict_records) == 1 + 1  # real trial + recorded unscheduled not_run_budget
    assert strict_records[-1].execution["status"] == "not_run_budget"

    loose = EventCostAdapter(0.5)
    loose_records = run_with(loose, repetitions=2, total_budget_usd=1.00, per_trial_reserve_usd=0.0)
    assert loose.run_count == 2
    assert len(loose_records) == 2


def test_reserve_defaults_to_largest_cost_observed_so_far():
    """After a cheap first trial, remaining budget >= observed max still schedules the next trial."""
    adapter = EventCostAdapter(0.1)

    records = run_with(adapter, repetitions=3, total_budget_usd=0.25)

    # trial1: spent=0.1 remaining=0.15 reserve=0.1 -> schedule; trial2: spent=0.2 rem=0.05 -> stop
    assert adapter.run_count == 2
    assert len(records) == 2 + 1  # two real trials + recorded unscheduled not_run_budget
