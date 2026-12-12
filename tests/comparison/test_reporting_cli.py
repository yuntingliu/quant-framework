"""Tests for experiment summary reporting, config freeze fingerprint, and CLI entrypoint."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from apps.api.services.comparison import (
    ComparisonRunner,
    Config,
    Limits,
    TaskLoader,
    compute_config_fingerprint,
    create_adapter,
    summarize_experiment,
)
from apps.api.services.comparison.__main__ import main


def test_config_fingerprint_is_deterministic_sensitive_and_redacts_secrets():
    tasks = TaskLoader().load_subset(["data-coverage-gap-scope"])
    adapters = {c: create_adapter(c) for c in (Config.A, Config.B, Config.C)}
    limits = Limits(time_s=120, max_tool_calls=12, max_attempts=1)
    profile_one = {"id": "ds", "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-secret-1"}
    profile_two = {"id": "ds", "model": "deepseek-chat", "base_url": "https://api.deepseek.com/v1", "api_key": "sk-secret-2"}

    fp1 = compute_config_fingerprint([Config.A, Config.B, Config.C], tasks, adapters=adapters, model_profile=profile_one, limits=limits)
    fp2 = compute_config_fingerprint([Config.C, Config.A, Config.B], tasks, adapters=adapters, model_profile=profile_two, limits=limits)
    fp_diff = compute_config_fingerprint(
        [Config.A, Config.B, Config.C],
        tasks,
        adapters=adapters,
        model_profile=profile_one,
        limits=Limits(time_s=60, max_tool_calls=12, max_attempts=1),
    )

    assert len(fp1) == 64
    assert fp1 == fp2  # order-insensitive across configs & api_key excluded
    assert fp1 != fp_diff


def test_runner_write_summary_generates_redacted_experiment_summary(tmp_path):
    adapters = {c: create_adapter(c) for c in (Config.A, Config.B, Config.C)}
    records = ComparisonRunner().run(
        [Config.A, Config.B, Config.C],
        task_subset=["data-coverage-gap-scope"],
        repetitions=1,
        paired=True,
        seed=7,
        use_doubles=True,
        adapters=adapters,
        artifact_dir=str(tmp_path),
        experiment_id="exp-test-1",
        write_summary=True,
    )
    summary_path = tmp_path / "experiment_summary.json"
    assert summary_path.is_file()
    payload = json.loads(summary_path.read_text(encoding="utf-8"))
    assert payload["experiment_id"] == "exp-test-1"
    assert len(payload["config_fingerprint_sha256"]) == 64
    assert payload["total_trials"] == 3
    assert payload["by_config"]["B"]["completion_rate"] == 1.0
    assert payload["paired_bc_parity"]["total_pairs"] == 1
    assert payload["paired_bc_parity"]["entry_point_parity_rate"] == 1.0
    assert payload["paired_bc_parity"]["tool_envelope_parity_rate"] == 1.0
    assert summarize_experiment(records)["total_trials"] == 3


def test_cli_main_and_module_invocation_produce_summary(tmp_path, capsys):
    out_main = tmp_path / "cli_main"
    rc = main(
        [
            "--configs",
            "A,B,C",
            "--mode",
            "double",
            "--tasks",
            "data-coverage-gap-scope",
            "--seed",
            "11",
            "--out",
            str(out_main),
        ]
    )
    assert rc == 0
    stdout_obj = json.loads(capsys.readouterr().out)
    assert stdout_obj["total_trials"] == 3
    assert (out_main / "experiment_summary.json").is_file()
    assert len(list(out_main.glob("trial_*.json"))) == 3

    out_sub = tmp_path / "cli_sub"
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "apps.api.services.comparison",
            "--configs",
            "B,C",
            "--mode",
            "double",
            "--tasks",
            "data-coverage-gap-scope",
            "--out",
            str(out_sub),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    sub_obj = json.loads(proc.stdout)
    assert sub_obj["total_trials"] == 2
    assert sub_obj["paired_bc_parity"]["tool_envelope_parity_rate"] == 1.0
