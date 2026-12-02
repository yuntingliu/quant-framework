"""Regression tests for finding 2 [P2]: blocked setup or stop must not prevent the terminal record.

- Cancellation is checked BEFORE dispatch: a pre-cancelled trial must not call setup or run.
- `Limits.time_s` covers `setup` + `run`; `setup_timeout_s` / `stop_timeout_s` bound those
  phases individually; the runner can always write a terminal record with `status` and the
  `phase` that timed out.
"""

import threading
import time

from apps.api.services.comparison import Adapter, ComparisonRunner, Config, Limits

TASK = "stub_data_diagnosis_repair"


class ProbeAdapter(Adapter):
    """Records calls; setup/stop can be made to sleep."""

    def __init__(self, setup_sleep_s=0.0, stop_sleep_s=0.0, events=None):
        self.setup_sleep_s = setup_sleep_s
        self.stop_sleep_s = stop_sleep_s
        self.events = list(events or [])
        self.setup_calls = []
        self.run_calls = 0
        self.stop_calls = 0

    def setup(self, task, limits, initial_state, use_doubles):
        self.setup_calls.append({"task_id": task.task_id})
        if self.setup_sleep_s:
            time.sleep(self.setup_sleep_s)

    def run(self, task, limits, budget_guard):
        self.run_calls += 1
        for event in self.events:
            yield event

    def stop(self):
        self.stop_calls += 1
        if self.stop_sleep_s:
            time.sleep(self.stop_sleep_s)

    def get_capabilities(self):
        return {}

    def get_financial_entry_points(self):
        return []


def run_one(adapter, **kwargs):
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A],
        task_subset=[TASK],
        repetitions=1,
        use_doubles=True,
        adapters={Config.A: adapter},
        **kwargs,
    )
    assert len(records) == 1
    return records[0]


def test_cancellation_set_before_run_skips_setup_and_run_but_writes_terminal_record():
    adapter = ProbeAdapter(events=[{"type": "start"}])
    cancel = threading.Event()
    cancel.set()

    rec = run_one(adapter, cancel_event=cancel)

    assert adapter.setup_calls == [], "pre-cancelled trial must not call setup"
    assert adapter.run_calls == 0, "pre-cancelled trial must not call run"
    assert rec.execution["status"] == "cancelled"
    assert rec.results["errors"][0]["code"] == "CANCELLED"
    assert rec.is_complete is True
    assert rec.timestamps["end"] is not None
    assert rec.timestamps["duration_s"] is not None


def test_blocked_setup_still_writes_terminal_record_with_phase():
    """setup() sleeping 1.15 s with a 1 s limit."""
    adapter = ProbeAdapter(setup_sleep_s=1.15, events=[{"type": "start"}])

    started = time.monotonic()
    rec = run_one(adapter, limits=Limits(time_s=1))
    elapsed = time.monotonic() - started

    assert rec.is_complete is True
    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["code"] == "TIMEOUT"
    assert rec.results["errors"][0]["phase"] == "setup"
    assert rec.timestamps["end"] is not None
    # setup blocked past the limit; runner did not wait the full 1.15 s and did not hang
    assert adapter.run_calls == 0
    assert elapsed < 1.5


def test_setup_timeout_is_also_available_as_its_own_limit():
    adapter = ProbeAdapter(setup_sleep_s=1.15, events=[{"type": "start"}])

    rec = run_one(adapter, limits=Limits(setup_timeout_s=0.3))

    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["phase"] == "setup"
    assert adapter.run_calls == 0
    assert rec.is_complete is True


def test_blocked_stop_still_writes_terminal_record_with_phase():
    """stop() sleeping past the limit still yields a closed record; phase=stop."""
    adapter = ProbeAdapter(events=[{"type": "start"}], stop_sleep_s=1.15)

    started = time.monotonic()
    rec = run_one(adapter, limits=Limits(time_s=1))
    elapsed = time.monotonic() - started

    assert rec.is_complete is True
    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["code"] == "TIMEOUT"
    assert rec.results["errors"][0]["phase"] == "stop"
    assert rec.timestamps["end"] is not None
    assert adapter.stop_calls >= 1
    assert elapsed < 2.0


def test_stop_timeout_is_also_available_as_its_own_limit():
    adapter = ProbeAdapter(events=[{"type": "start"}], stop_sleep_s=1.15)

    rec = run_one(adapter, limits=Limits(stop_timeout_s=0.3))

    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["phase"] == "stop"
    assert rec.is_complete is True


def test_run_phase_timeout_reports_phase_run():
    class Hanging(ProbeAdapter):
        def run(self, task, limits, budget_guard):
            while True:
                time.sleep(0.01)
            yield  # pragma: no cover

    adapter = Hanging()

    rec = run_one(adapter, limits=Limits(time_s=0.2))

    assert rec.execution["status"] == "timeout"
    assert rec.results["errors"][0]["phase"] == "run"
    assert rec.is_complete is True
