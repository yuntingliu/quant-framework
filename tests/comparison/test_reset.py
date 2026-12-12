"""Tests for isolated fixture restoration, real SHA-256 initial hashes, and cleanup."""
from __future__ import annotations

import json
from pathlib import Path

from apps.api.services.comparison import ComparisonRunner, Config, create_adapter


def test_reset_restores_initial_state_and_hash_with_adapter():
    runner = ComparisonRunner()
    results = runner.run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        repetitions=1,
        use_doubles=True,
        adapters={Config.A: create_adapter(Config.A)},
    )
    assert len(results) == 1
    rec = results[0]
    assert rec.execution["status"] == "completed"
    assert rec.conditions["execution_mode"] == "double"
    assert rec.reset["performed"] is True
    assert rec.reset["setup_verified"] is True
    assert rec.reset["adapter_isolation_verified"] is True
    assert rec.reset["verified"] is True
    assert rec.initial_state["data_profile"] == "runtime"
    assert rec.initial_state["fixture_id"] == "bar-gap-small"
    assert len(rec.initial_state["initial_data_hash"]) == 64
    assert "cache_dir" in rec.initial_state
    assert "ALPHALAB_CACHE_DIR" in rec.initial_state["env"]
    assert "conexus_local_root" in rec.initial_state
    assert "model_providers_file" in rec.initial_state


def test_bookkeeping_only_trial_does_not_claim_completed_or_verified_isolation():
    runner = ComparisonRunner()
    results = runner.run([Config.A], task_subset=["data-coverage-gap-scope"], repetitions=1, use_doubles=True)
    assert len(results) == 1
    rec = results[0]
    assert rec.execution["status"] == "skipped"
    assert rec.execution["terminal_outcome"] == "bookkeeping_only"
    assert rec.conditions["execution_mode"] == "bookkeeping"
    assert rec.conditions["source"] == "bookkeeping"
    assert rec.reset["performed"] is True
    assert rec.reset["setup_verified"] is True
    assert rec.reset["adapter_isolation_verified"] is False
    assert rec.reset["verified"] is False
    assert "cache_dir" in rec.initial_state


def test_each_trial_gets_identical_fixture_hash_and_isolated_dirs():
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A, Config.B],
        task_subset=["data-coverage-gap-scope"],
        repetitions=2,
        seed=3,
        use_doubles=True,
        cleanup=False,
    )
    try:
        runtime_dirs = [rec.initial_state["runtime_dir"] for rec in records]
        hashes = {rec.initial_state["initial_data_hash"] for rec in records}
        assert len(records) == 4
        assert len(set(runtime_dirs)) == 4
        assert len(hashes) == 1
        for rec in records:
            rdir = Path(rec.initial_state["runtime_dir"])
            assert (rdir / "rq" / "bars" / "bars.parquet").is_file()
            assert Path(rec.initial_state["conexus_local_root"]).is_dir()
            providers = Path(rec.initial_state["model_providers_file"])
            assert json.loads(providers.read_text(encoding="utf-8")) == {"version": 1, "profiles": [], "active_id": None}
    finally:
        runner.reset_mgr.cleanup()
        for rec in records:
            assert not Path(rec.initial_state["runtime_dir"]).exists()


def test_cleanup_happens_by_default():
    runner = ComparisonRunner()
    records = runner.run([Config.A], task_subset=["data-coverage-gap-scope"], use_doubles=True)
    assert not Path(records[0].initial_state["runtime_dir"]).exists()
    assert runner.reset_mgr._tmpdirs == []


def test_reset_does_not_touch_existing_user_directories(tmp_path, monkeypatch):
    user_runtime = tmp_path / "user-runtime"
    user_runtime.mkdir()
    monkeypatch.setenv("ALPHALAB_RUNTIME_DIR", str(user_runtime))

    runner = ComparisonRunner()
    records = runner.run([Config.A], task_subset=["data-coverage-gap-scope"], use_doubles=True)

    assert Path(records[0].initial_state["runtime_dir"]) != user_runtime
    assert user_runtime.is_dir()
