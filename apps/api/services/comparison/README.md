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
- **Shared experiment budget:** `total_budget_usd` is enforced cumulatively across all trials in a `ComparisonRunner.run()` call, reconciling both `budget_guard.add_cost()` and event-reported `cost_usd` without double-counting and halting subsequent trials once exhausted.
- **Bounded lifecycle:** `limits.time_s` starts before `adapter.setup()`, pre-set `cancel_event` skips `setup()` and `run()`, and `adapter.stop()` runs with a bounded wait so terminal `TrialRecord` JSON files always close and persist.
- **Redaction:** Persisted records scrub secrets, bearer tokens, API keys, and absolute filesystem paths while preserving `/api/...` routes, SHA-256 fixture digests, and Git commit SHAs.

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
.venv/bin/python -m pytest tests/comparison -q
```
