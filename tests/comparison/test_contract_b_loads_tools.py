"""Contract and B/C execution parity tests for AlphaLab tool entry points."""
from __future__ import annotations

import json

import pytest

from apps.api.services.comparison import (
    BudgetGuard,
    Config,
    LocalApiServer,
    OpenCodeAdapter,
    ResetManager,
    TaskLoader,
    ToolBridge,
    create_adapter,
    extract_tool_endpoints,
)
from apps.api.services.comparison.adapters import tools_dir

# Pinned set of (method, endpoint) pairs parsed from Project-Files.tool.json and Project-Run.tool.json.
EXPECTED_ENDPOINTS = {
    ("GET", "/api/agent/context"),
    ("POST", "/api/agent/data-tools/{arg}/invoke"),
    ("POST", "/api/backtests/batches"),
    ("POST", "/api/backtests/compare"),
    ("POST", "/api/backtests/jobs"),
    ("GET", "/api/backtests/jobs/{arg}"),
    ("GET", "/api/backtests/jobs/{arg}/wait"),
    ("GET", "/api/backtests/{arg}/analysis"),
    ("GET", "/api/backtests/{arg}/attribution"),
    ("GET", "/api/backtests/{arg}/events"),
    ("GET", "/api/backtests/{arg}/robustness"),
    ("GET", "/api/backtests/{arg}/signals"),
    ("GET", "/api/backtests/{arg}/summary"),
    ("GET", "/api/backtests/{arg}/validation"),
    ("POST", "/api/conexus/outputs/prepare"),
    ("GET", "/api/data-sync/jobs"),
    ("GET", "/api/data-sync/jobs/{arg}"),
    ("POST", "/api/data-sync/jobs/{arg}/cancel"),
    ("GET", "/api/data-sync/recipes/{arg}"),
    ("PUT", "/api/data-sync/recipes/{arg}"),
    ("POST", "/api/data-sync/recipes/{arg}/jobs"),
    ("POST", "/api/data-sync/recipes/{arg}/plan"),
    ("GET", "/api/data/factors/returns"),
    ("GET", "/api/data/fundamentals"),
    ("GET", "/api/data/market/bars"),
    ("POST", "/api/market/custom-risk-factor/evaluate"),
    ("GET", "/api/strategy/factor-templates"),
    ("GET", "/api/strategy/projects"),
    ("POST", "/api/strategy/projects"),
    ("DELETE", "/api/strategy/projects/{arg}"),
    ("GET", "/api/strategy/projects/{arg}"),
    ("POST", "/api/strategy/projects/{arg}/default-migration"),
    ("PUT", "/api/strategy/projects/{arg}/draft"),
    ("POST", "/api/strategy/projects/{arg}/edits"),
    ("GET", "/api/strategy/projects/{arg}/entrypoints/{arg}/source"),
    ("POST", "/api/strategy/projects/{arg}/factor-templates/{arg}"),
    ("POST", "/api/strategy/projects/{arg}/factors"),
    ("POST", "/api/strategy/projects/{arg}/factors/{arg}/history"),
    ("POST", "/api/strategy/projects/{arg}/factors/{arg}/research"),
    ("POST", "/api/strategy/projects/{arg}/factors/{arg}/snapshot"),
    ("PUT", "/api/strategy/projects/{arg}/metadata"),
    ("POST", "/api/strategy/projects/{arg}/preview"),
    ("POST", "/api/strategy/projects/{arg}/strategies"),
    ("PUT", "/api/strategy/projects/{arg}/strategies/{arg}/name"),
    ("GET", "/api/validation/projects/{arg}"),
    ("PUT", "/api/validation/projects/{arg}"),
}


def as_pairs(entry_points):
    return {(entry["method"], entry["endpoint"]) for entry in entry_points}


def test_tool_files_exist_and_declare_the_expected_tools(tool_files):
    files = json.loads(tool_files["Project-Files.tool.json"].read_text(encoding="utf-8"))
    run = json.loads(tool_files["Project-Run.tool.json"].read_text(encoding="utf-8"))
    assert files["toolName"] == "alphalab_project_files"
    assert run["toolName"] == "alphalab_project_run"


def test_parser_matches_the_real_request_definitions():
    parsed = as_pairs(extract_tool_endpoints())
    assert parsed == EXPECTED_ENDPOINTS


def test_config_b_and_c_share_exact_endpoints_and_a_has_none(sample_task, dummy_limits):
    adapter_a = create_adapter(Config.A)
    adapter_b = create_adapter(Config.B)
    adapter_c = create_adapter(Config.C)
    for adapter in (adapter_a, adapter_b, adapter_c):
        adapter.setup(sample_task, dummy_limits, {}, use_doubles=True)

    assert adapter_a.get_financial_entry_points() == []
    assert adapter_a.get_capabilities()["has_financial_tools"] is False
    assert as_pairs(adapter_b.get_financial_entry_points()) == EXPECTED_ENDPOINTS
    assert as_pairs(adapter_c.get_financial_entry_points()) == EXPECTED_ENDPOINTS
    assert adapter_b.get_capabilities()["loads_tool_jsons"] is True


def test_parsing_a_missing_tool_file_fails_loudly(tmp_path, sample_task, dummy_limits):
    adapter = OpenCodeAdapter(Config.B, base_dir=tmp_path)
    with pytest.raises(FileNotFoundError):
        adapter.setup(sample_task, dummy_limits, {}, use_doubles=True)


def test_config_d_is_not_implemented():
    with pytest.raises(ValueError):
        create_adapter(Config.D)


def test_parser_ignores_unrelated_string_literals_and_resolves_ternaries(tmp_path):
    (tmp_path / "Project-Files.tool.json").write_text(
        json.dumps({"toolName": "x", "code": "const notARequest = '/api/nope';"}),
        encoding="utf-8",
    )
    assert extract_tool_endpoints(("Project-Files.tool.json",), base_dir=tmp_path) == []

    code = "await call('/api/backtests/jobs/'+id+(command==='a'?'/wait':'/status'),{method:'PUT'})"
    (tmp_path / "Project-Run.tool.json").write_text(json.dumps({"toolName": "x", "code": code}), encoding="utf-8")
    assert as_pairs(extract_tool_endpoints(("Project-Run.tool.json",), base_dir=tmp_path)) == {
        ("PUT", "/api/backtests/jobs/{arg}/wait"),
        ("PUT", "/api/backtests/jobs/{arg}/status"),
    }


def test_bc_execution_parity_against_isolated_backend():
    task = TaskLoader().load_subset(["data-coverage-gap-scope"])[0]
    calls = [
        {"tool": "alphalab_project_run", "input": {"command": "data.validate", "args": {"dataset": "rq.bars", "as_of": "2025-05-07", "fail_on_gap": True}}},
        {"tool": "alphalab_project_run", "input": {"command": "data.query", "args": {"dataset": "rq.paused", "symbols": ["600000.SH"], "limit": 5}}},
        {"tool": "alphalab_project_run", "input": {"command": "backtest.run", "args": {"project_id": "sdk-v1-default", "start_date": "2024-01-01", "end_date": "2025-05-07"}}},
    ]

    def run_for(cfg: Config):
        reset_mgr = ResetManager()
        try:
            env = reset_mgr.create_isolated_env(task)
            state = {"runtime_dir": env["ALPHALAB_RUNTIME_DIR"], "app_data_dir": env["ALPHALAB_APP_DATA_DIR"], "conexus_local_root": env["CONEXUS_LOCAL_ROOT"], "model_providers_file": env["ALPHALAB_MODEL_PROVIDERS_FILE"]}
            guard = BudgetGuard(max_tool_calls=10)
            with LocalApiServer(state) as api:
                bridge = ToolBridge(tools_dir(), api.origin, task)
                events = list(bridge.dispatch_batch(calls, guard))
            return events, env["_initial_data_hash"]
        finally:
            reset_mgr.cleanup()

    b_events, b_hash = run_for(Config.B)
    c_events, c_hash = run_for(Config.C)

    assert b_hash == c_hash
    b_envelopes = [e["envelope"] for e in b_events if e["type"] == "tool.executed"]
    c_envelopes = [e["envelope"] for e in c_events if e["type"] == "tool.executed"]
    assert b_envelopes == c_envelopes
    assert b_envelopes[0]["data_status"] == "failed"
    assert b_envelopes[0]["metrics"]["missing_keys"] == 30
    assert b_envelopes[2]["error_code"] == "PERMISSION_DENIED"


def test_parser_detects_mutation_in_finite_action_dispatch(tmp_path, tool_files):
    for name, src in tool_files.items():
        (tmp_path / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    mutated_path = tmp_path / "Project-Run.tool.json"
    mutated_text = mutated_path.read_text(encoding="utf-8").replace("backtest.attribution", "backtest.custom_audit")
    assert "backtest.custom_audit" in mutated_text
    mutated_path.write_text(mutated_text, encoding="utf-8")

    parsed = as_pairs(extract_tool_endpoints(base_dir=tmp_path))
    assert ("GET", "/api/backtests/{arg}/custom_audit") in parsed
    assert ("GET", "/api/backtests/{arg}/attribution") not in parsed


def test_opencode_adapter_core_compiles_and_imports_cleanly():
    import importlib
    import py_compile
    from pathlib import Path

    module_path = Path(__file__).resolve().parents[2] / "integrations" / "opencode" / "adapter_core.py"
    py_compile.compile(str(module_path), doraise=True)
    mod = importlib.import_module("integrations.opencode.adapter_core")
    assert mod.OpenCodeAdapter is OpenCodeAdapter
    assert mod.ToolBridge is ToolBridge
    assert mod.create_adapter is create_adapter


def test_prompts_are_untruncated_and_tool_schemas_preserve_command_enums():
    from apps.api.services.comparison.adapters import (
        _load_skill_and_prompts,
        _tool_schemas,
        load_tool_jsons,
    )

    for cfg in (Config.B, Config.C):
        prompt = _load_skill_and_prompts(cfg)
        assert "data.validate" in prompt
        assert "data.query" in prompt

    schemas = _tool_schemas(load_tool_jsons())
    by_name = {item["function"]["name"]: item["function"]["parameters"] for item in schemas}
    assert "data.validate" in by_name["alphalab_project_run"]["properties"]["command"]["enum"]
    assert "files.read" in by_name["alphalab_project_files"]["properties"]["command"]["enum"]
    assert "default" not in by_name["alphalab_project_run"]["properties"]["confirm_python_execution"]
