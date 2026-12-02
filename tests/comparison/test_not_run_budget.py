"""Follow-up A: unscheduled trials are recorded, not omitted.

When scheduling stops because the remaining budget cannot cover more work, every
unscheduled trial appears in the experiment output with status "not_run_budget"
(config, repetition, seeded position, remaining budget at that point).
"""

import pytest

from apps.api.services.comparison import ComparisonRunner, Config

TASK = "stub_data_diagnosis_repair"


class EventCostAdapter:
    """Charges `cost_usd` per trial purely through an emitted event."""

    def __init__(self, cost_usd):
        self.cost_usd = cost_usd
        self.run_count = 0

    def setup(self, task, limits, initial_state, use_doubles):
        pass

    def run(self, task, limits, budget_guard):
        self.run_count += 1
        yield {"type": "usage", "cost_usd": self.cost_usd}

    def stop(self):
        pass

    def get_capabilities(self):
        return {}

    def get_financial_entry_points(self):
        return []


def test_unscheduled_second_trial_is_recorded_not_run_budget():
    """total_budget_usd=1.00, two repetitions at $0.75: the second appears as not_run_budget."""
    adapter = EventCostAdapter(0.75)
    runner = ComparisonRunner()

    records = runner.run(
        [Config.A],
        task_subset=[TASK],
        repetitions=2,
        interleave=False,
        total_budget_usd=1.00,
        adapters={Config.A: adapter},
    )

    # second trial did not run
    assert adapter.run_count == 1

    # ...but it is recorded in the experiment output
    assert len(records) == 2
    first, second = records
    assert first.execution["status"] == "completed"

    assert second.execution["status"] == "not_run_budget"
    assert second.config is Config.A
    assert second.task_id == TASK
    assert second.is_complete is True
    # repetition index of the unscheduled trial
    assert second.reproducibility["repetition_index"] == 1
    assert second.reproducibility["repetition_count"] == 2
    # seeded position in the (interleaved) plan
    assert second.reproducibility["interleaved_order"] == 1
    assert second.reproducibility["plan_size"] == 2
    # remaining budget at that point
    assert second.budget["remaining_usd"] == pytest.approx(0.25)
    assert second.budget["total_spent_usd"] == pytest.approx(0.75)
    assert second.budget["spent_usd"] == 0.0
    assert second.budget["total_budget_usd"] == 1.00
    # nothing was dispatched for it
    assert second.execution["events"] == []
    assert second.results["errors"][0]["code"] == "NOT_RUN_BUDGET"
    assert second.reset["performed"] is False
    assert second.reset["verified"] is False
    # experiment total does not silently exceed the budget
    assert sum(r.budget["spent_usd"] for r in records) <= 1.00
    assert records[-1].budget["total_spent_usd"] <= 1.00


def test_all_unscheduled_trials_are_recorded_with_seeded_positions():
    adapter = EventCostAdapter(1.00)  # first trial consumes the whole budget
    runner = ComparisonRunner()

    records = runner.run(
        [Config.A],
        task_subset=[TASK],
        repetitions=4,
        seed=7,
        total_budget_usd=1.00,
        adapters={Config.A: adapter},
    )

    assert adapter.run_count == 1
    # one real + all remaining unscheduled
    not_run = [r for r in records if r.execution["status"] == "not_run_budget"]
    assert len(records) == 4
    assert len(not_run) == 3
    # seeded positions are the actual shuffled-plan positions, contiguous, no gaps
    positions = sorted(r.reproducibility["interleaved_order"] for r in records)
    assert positions == [0, 1, 2, 3]
    assert all(r.reproducibility["plan_size"] == 4 for r in records)
    assert all(r.reproducibility["interleave_seed"] == 7 for r in records)
    assert all(r.budget["remaining_usd"] == pytest.approx(0.0) for r in not_run)
