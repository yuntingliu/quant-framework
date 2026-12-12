# Comparison Runner (Issue #8)

Thin experimental harness comparing agent configurations A, B, and C under matched data, permissions, and budgets, recording one redacted `TrialRecord` JSON per trial.

## Configurations

| Config | Agent | Financial Tools & Entry Points |
|---|---|---|
| `A` | OpenCode | None (SDK documentation only) |
| `B` | OpenCode | Loads `Project-Files.tool.json` and `Project-Run.tool.json` via `ToolBridge` + `alphalab-sdk-v1` skill |
| `C` | Conexus single agent | Same 46 concrete AlphaLab entry points and `SKILL.md` inside the Conexus research harness prompt |
| `D` | Deferred | Multi-agent configuration (`create_adapter(Config.D)` raises `ValueError`) |

## Execution Semantics

- **Execution modes:** `conditions["execution_mode"]` distinguishes `"bookkeeping"` (no adapter passed; recorded as `status="skipped"` with `reset["verified"]=False`), `"double"` (deterministic zero-cost runs against isolated real AlphaLab fixtures), and `"live"` (opt-in model HTTP loop).
- **Shared experiment budget & task limits:** `total_budget_usd` is enforced cumulatively across all trials in a `ComparisonRunner.run()` call without double-counting event costs. Per-task budget defaults (`max_wall_seconds`, `max_tool_calls`, `max_model_cost_usd`, `max_attempts`) merge into effective `Limits` (caller overrides win), are recorded under `conditions["limits"]`, and trigger `LIMIT_EXCEEDED` (`TrialLimitExceeded`) when exceeded.
- **Live-loop caps & API error resilience:** `_BaseAgentAdapter` records `max_output_tokens` and `max_live_turns` in `conditions["limits"]`, retries transient HTTP failures (`429`/`502`/`503`/`504`, timeouts, transport errors) up to `max_attempts`, classifies non-limit failures explicitly (`content_filter`, malformed responses, HTTP errors as `INFRA_ERROR`; HTTP/tool timeouts as `TIMEOUT`), treats turn exhaustion or `finish_reason="length"` as `LIMIT_EXCEEDED` rather than `completed`, and returns structured `INVALID_TOOL_ARGUMENTS` errors to the model when tool arguments fail JSON parsing.
- **Bounded lifecycle & tool timeouts:** `ToolBridge` derives each subprocess timeout from the tool JSON's declared `timeoutMs` bounded by the trial deadline, classifying `subprocess.TimeoutExpired` as `TIMEOUT`. `limits.time_s` covers `adapter.setup()`, pre-set `cancel_event` skips `setup()` and `run()`, and `adapter.stop()` uses a bounded wait so terminal `TrialRecord` JSON files always close and persist.
- **Redaction & experiment reporting:** Persisted records scrub secrets, bearer tokens, API keys, and absolute paths while preserving `/api/...` routes, SHA-256 digests, and Git commit SHAs. Pass `write_summary=True` (or use the CLI) to also write `experiment_summary.json` with `config_fingerprint_sha256`, per-config rates, and paired B/C parity.
- **Endpoint extraction & upgrade path:** `extract_tool_endpoints()` dynamically parses `Project-Files.tool.json` and `Project-Run.tool.json` at runtime (and hashes them into `config_fingerprint_sha256`), while `tests/comparison/test_contract_b_loads_tools.py` pins the expected 46 routes so upstream runtime upgrades fail CI loudly on drift. Missing tool JSONs fail closed in `setup()`; unknown or removed commands fail explicitly (`PERMISSION_DENIED` or `PROJECT_RUN_FAILED`/`PROJECT_FILES_FAILED`) and never fall back to bookkeeping mode.

## Usage

```python
from apps.api.services.comparison import ComparisonRunner, Config, Limits, create_adapter

runner = ComparisonRunner()  # Loads benchmark/tasks/ when present, else 6 built-in analyst tasks
records = runner.run(
    [Config.A, Config.B, Config.C],
    repetitions=2,
    paired=True,
    seed=42,
    use_doubles=True,  # Default: zero-cost test doubles
    limits=Limits(time_s=120, steps=40, max_tool_calls=18),
    adapters={c: create_adapter(c) for c in (Config.A, Config.B, Config.C)},
)
```

Real model runs require `use_doubles=False`, `budget_opt_in=True`, and an explicit `total_budget_usd`. Active provider settings are read from `apps.api.services.model_provider_service.active_profile()` (`ALPHALAB_MODEL_PROVIDERS_FILE` or `CONEXUS_MODEL_*`). Persisted trial records automatically redact secrets and absolute paths via `redact_obj`.

## Verification

```bash
.venv/bin/python -m apps.api.services.comparison --mode double --paired --seed 42 --out /tmp/cmp_out
.venv/bin/python -m pytest tests/comparison -q
```
