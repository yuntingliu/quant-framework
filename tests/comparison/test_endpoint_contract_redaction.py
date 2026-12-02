"""Regression tests for finding 4 [P2]: endpoint contract and redaction.

(a) Where tool dispatch has a finite list of actions, pin concrete action routes instead of
    a {arg} placeholder; changing one such route in a temporary copy of the tool JSON
    changes the extracted inventory.
(b) JSON export preserves validated route templates and fingerprint fields (fixture
    SHA-256 hashes, git commit ids) while still redacting credentials and local paths;
    a Config B export must not turn all endpoints into <abs-path>.
"""

import json
import shutil

from apps.api.services.comparison import Config, create_adapter, redact_obj
from apps.api.services.comparison.adapters import TOOL_FILES, extract_tool_endpoints, tools_dir

FINITE_ACTIONS = ["validation", "analysis", "attribution", "robustness", "signals"]
SHA256 = "a" * 64
GIT_COMMIT = "0123456789abcdef0123456789abcdef01234567"  # 40-hex sha1-style commit id


def as_pairs(entry_points):
    return {(entry["method"], entry["endpoint"]) for entry in entry_points}


# ---------- 4a: finite-action dispatch pins concrete routes ----------

def test_finite_action_dispatch_pins_concrete_action_routes():
    parsed = as_pairs(extract_tool_endpoints())

    for action in FINITE_ACTIONS:
        assert ("GET", f"/api/backtests/{{arg}}/{action}") in parsed, action
    assert ("GET", "/api/backtests/{arg}/{arg}") not in parsed


def test_changing_one_concrete_action_route_in_a_temp_copy_changes_the_inventory(tmp_path):
    base = tools_dir()
    for name in TOOL_FILES:
        shutil.copy(base / name, tmp_path / name)

    before = as_pairs(extract_tool_endpoints(base_dir=tmp_path))
    assert ("GET", "/api/backtests/{arg}/attribution") in before

    # change ONE concrete action in the finite dispatch list inside the tool JSON
    tool_path = tmp_path / "Project-Run.tool.json"
    data = json.loads(tool_path.read_text(encoding="utf-8"))
    assert "backtest.attribution" in data["code"]
    data["code"] = data["code"].replace("backtest.attribution", "backtest.attribution_renamed")
    tool_path.write_text(json.dumps(data), encoding="utf-8")

    after = as_pairs(extract_tool_endpoints(base_dir=tmp_path))
    assert after != before
    assert ("GET", "/api/backtests/{arg}/attribution") not in after
    assert ("GET", "/api/backtests/{arg}/attribution_renamed") in after
    # only that route changed
    assert before - after == {("GET", "/api/backtests/{arg}/attribution")}
    assert after - before == {("GET", "/api/backtests/{arg}/attribution_renamed")}


# ---------- 4b: redaction preserves route templates and fingerprints ----------

def test_redaction_preserves_route_templates_and_fingerprints_but_redacts_secrets_and_paths():
    obj = {
        "endpoint": "/api/backtests/jobs/{arg}/wait",
        "route": "/api/agent/data-tools/{arg}/invoke",
        "method": "GET",
        "fixture_sha256": SHA256,
        "sha256": SHA256,
        "git_commit": GIT_COMMIT,
        "commit_id": GIT_COMMIT,
        "commit": GIT_COMMIT,
        "fingerprint": SHA256,
        # credentials must still be redacted
        "token": "sk-" + "x" * 24,
        "api_key": "plain-secret",
        "password": "hunter2",
        "authorization": "Bearer abc.def.ghi",
        # local paths must still be redacted
        "windows_path": "C:\\Users\\someone\\private\\report.csv",
        "unix_path": "/home/someone/private/report.csv",
    }

    redacted = redact_obj(obj)

    # routes intact
    assert redacted["endpoint"] == "/api/backtests/jobs/{arg}/wait"
    assert redacted["route"] == "/api/agent/data-tools/{arg}/invoke"
    assert redacted["method"] == "GET"
    # fingerprints intact
    assert redacted["fixture_sha256"] == SHA256
    assert redacted["sha256"] == SHA256
    assert redacted["git_commit"] == GIT_COMMIT
    assert redacted["commit_id"] == GIT_COMMIT
    assert redacted["commit"] == GIT_COMMIT
    assert redacted["fingerprint"] == SHA256
    # secrets still redacted
    assert redacted["token"] == "<redacted>"
    assert redacted["api_key"] == "<redacted>"
    assert redacted["password"] == "<redacted>"
    assert redacted["authorization"] == "<redacted>"
    assert "sk-" + "x" * 24 not in json.dumps(redacted)
    # local paths still redacted
    assert redacted["windows_path"] == "<abs-path>"
    assert redacted["unix_path"] == "<abs-path>"
    assert "someone" not in json.dumps(redacted)


def test_config_b_export_does_not_turn_all_endpoints_into_abs_path(sample_task, dummy_limits):
    adapter = create_adapter(Config.B)
    adapter.setup(sample_task, dummy_limits, {}, use_doubles=True)
    endpoints = adapter.get_financial_entry_points()
    assert endpoints, "config B must expose financial entry points"

    exported = redact_obj({"execution": {"financial_entry_points": endpoints}})

    exported_endpoints = exported["execution"]["financial_entry_points"]
    assert len(exported_endpoints) == len(endpoints)
    routes = [entry["endpoint"] for entry in exported_endpoints]
    assert "<abs-path>" not in routes
    assert all(route.startswith("/api/") for route in routes)
    assert set(routes) == {entry["endpoint"] for entry in endpoints}
    # no route was redacted anywhere in the serialized export
    assert "<abs-path>" not in json.dumps(exported["execution"]["financial_entry_points"])
