"""Tests for TrialRecord JSON persistence, preparation-vs-delivery capture, and redaction."""
from __future__ import annotations

import json
from pathlib import Path

from apps.api.services.comparison import ComparisonRunner, Config, Limits

TOKEN = "sk-live-abcdef0123456789abcdef"
WINDOWS_PATH = "C:\\Users\\someone\\private\\report.csv"


def test_trial_record_is_persisted_with_redaction(tmp_path, make_adapter):
    adapter = make_adapter(
        events=[
            {
                "type": "log",
                "token": TOKEN,
                "api_key": "plain-secret",
                "path": str(tmp_path / "private" / "report.csv"),
                "message": f"Bearer {TOKEN} written to {WINDOWS_PATH}",
            },
            {"type": "outputs.prepared", "ok": True},
            {"type": "outputs.delivered", "ok": True, "findings": {"research_ready": False}},
        ]
    )
    artifacts = tmp_path / "artifacts"
    records = ComparisonRunner().run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        use_doubles=True,
        adapters={Config.A: adapter},
        artifact_dir=str(artifacts),
    )

    rec = records[0]
    files = list(artifacts.glob("*.json"))
    assert len(files) == 1
    assert files[0].name == f"{rec.trial_id}.json"
    text = files[0].read_text(encoding="utf-8")
    assert TOKEN not in text and "sk-" not in text and "plain-secret" not in text
    assert str(tmp_path) not in text and "C:\\Users" not in text

    payload = json.loads(text)
    ev = payload["execution"]["events"][0]
    assert ev["token"] == "<redacted>"
    assert ev["api_key"] == "<redacted>"
    assert ev["path"] == "<abs-path>"
    assert payload["execution"]["preparation_vs_delivery"] == {
        "prepared": True,
        "delivered": True,
        "findings": {"research_ready": False},
    }
    assert payload["execution"]["observation_complete"] is True
    assert payload["conditions"]["cache"] == "cold"
    assert payload["conditions"]["mode"] == "automated"
    assert payload["conditions"]["source"] == "double"
    assert payload["conditions"]["stage"] == "development"
    assert len(payload["conditions"]["permissions_sha256"]) == 64
    assert len(payload["reproducibility"]["task_version"]) == 64
    assert payload["results"]["semantic_outcome"] == "completed"
    assert payload["results"]["infrastructure_failure"] is False
    assert payload["results"]["delivered_artifacts"]["findings"] == {"research_ready": False}
    assert payload["resources"]["end_to_end_seconds"] >= 0.0
    assert payload["is_complete"] is True


def test_default_persistence_lives_in_trial_runtime_dir_and_cleans_up(make_adapter):
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        use_doubles=True,
        adapters={Config.A: make_adapter(events=[{"type": "start"}])},
        cleanup=False,
    )
    rec = records[0]
    record_path = Path(rec.initial_state["runtime_dir"]) / "trials" / f"{rec.trial_id}.json"
    assert record_path.is_file()
    runner.reset_mgr.cleanup()
    assert not record_path.exists()


def test_failed_trial_is_still_persisted(tmp_path, hanging_adapter):
    records = ComparisonRunner().run(
        [Config.A],
        task_subset=["data-coverage-gap-scope"],
        use_doubles=True,
        adapters={Config.A: hanging_adapter},
        limits=Limits(time_s=0.2),
        artifact_dir=str(tmp_path),
    )
    payload = json.loads((tmp_path / f"{records[0].trial_id}.json").read_text(encoding="utf-8"))
    assert payload["execution"]["status"] == "timeout"
    assert payload["is_complete"] is True
    assert payload["results"]["errors"][0]["code"] == "TIMEOUT"
