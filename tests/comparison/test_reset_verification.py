"""Regression tests for finding 3 [P2]: bookkeeping-only trials must not claim verified resets.

- A field on the trial record says whether the trial was bookkeeping-only, scripted, or live.
- The complete trial environment (including the isolated cache path) is passed to adapters.
- reset.verified=true ONLY after confirming the adapter actually used the intended state
  (adapter echoes the cache path it saw; runner compares it); otherwise verified=false and
  `reset.checked` records what was checked.
"""

import os

from apps.api.services.comparison import ComparisonRunner, Config

TASK = "stub_data_diagnosis_repair"


class EchoCacheAdapter:
    """Adapter that echoes the complete environment it was given, incl. isolated cache path."""

    def __init__(self):
        self.setup_initial_state = None
        self.observed_cache_dir = None
        self.observed_env = None

    def setup(self, task, limits, initial_state, use_doubles):
        self.setup_initial_state = dict(initial_state)
        env = initial_state.get("env") or initial_state.get("isolated_env") or {}
        self.observed_env = dict(env)
        self.observed_cache_dir = initial_state.get("cache_dir") or env.get("ALPHALAB_CACHE_DIR")

    def run(self, task, limits, budget_guard):
        yield {"type": "start"}

    def stop(self):
        pass

    def get_capabilities(self):
        return {}

    def get_financial_entry_points(self):
        return []


class ProbeParentCacheAdapter(EchoCacheAdapter):
    """Probe that 'sees' (and echoes) the PARENT process cache setting, not the isolated one."""

    def __init__(self):
        super().__init__()
        self.parent_cache_seen_at_construction = os.environ.get("ALPHALAB_CACHE_DIR")

    def setup(self, task, limits, initial_state, use_doubles):
        super().setup(task, limits, initial_state, use_doubles)
        # probe ignores the isolated environment handed to it and echoes what it saw in the parent
        self.observed_cache_dir = os.environ.get("ALPHALAB_CACHE_DIR") or self.parent_cache_seen_at_construction
        self.observed_env = {"ALPHALAB_CACHE_DIR": self.observed_cache_dir}


class SilentAdapter(EchoCacheAdapter):
    """Adapter that never echoes any cache path."""

    def setup(self, task, limits, initial_state, use_doubles):
        self.setup_initial_state = dict(initial_state)
        self.observed_cache_dir = None
        self.observed_env = None


def run_one(adapter=None, **kwargs):
    runner = ComparisonRunner()
    records = runner.run(
        [Config.A],
        task_subset=[TASK],
        repetitions=1,
        use_doubles=kwargs.pop("use_doubles", True),
        adapters=None if adapter is None else {Config.A: adapter},
        **kwargs,
    )
    assert len(records) == 1
    return records[0]


def test_bookkeeping_only_trial_is_not_verified():
    rec = run_one(adapter=None)

    assert rec.execution_mode == "bookkeeping_only"
    assert rec.reset["performed"] is True
    assert rec.reset["verified"] is False
    assert rec.reset["bookkeeping_only"] is True
    assert rec.reset["checked"], "record what was checked"
    assert any("no adapter" in str(item).lower() for item in rec.reset["checked"] + [rec.reset.get("reason", "")])


def test_documented_opt_in_example_without_adapters_is_not_verified():
    """The README 'real runs' example passes no adapters; reset must not claim verified."""
    runner = ComparisonRunner()

    records = runner.run(
        [Config.A],
        task_subset=[TASK],
        use_doubles=False,
        budget_opt_in=True,          # explicit human opt-in
        total_budget_usd=5.0,        # stated budget, required
    )

    assert len(records) == 1
    rec = records[0]
    assert rec.execution_mode == "bookkeeping_only"
    assert rec.reset["verified"] is False


def test_scripted_adapter_is_reported_as_scripted():
    rec = run_one(adapter=EchoCacheAdapter(), use_doubles=True)
    assert rec.execution_mode == "scripted"


def test_live_adapter_is_reported_as_live():
    rec = run_one(adapter=EchoCacheAdapter(), use_doubles=False, budget_opt_in=True, total_budget_usd=5.0)
    assert rec.execution_mode == "live"


def test_complete_trial_environment_including_cache_is_passed_to_adapter():
    adapter = EchoCacheAdapter()

    rec = run_one(adapter=adapter)

    initial = adapter.setup_initial_state
    assert initial is not None
    # complete trial environment
    for key in ("ALPHALAB_RUNTIME_DIR", "ALPHALAB_CACHE_DIR", "CONEXUS_LOCAL_ROOT", "ALPHALAB_MODEL_PROVIDERS_FILE"):
        assert key in initial["env"], key
        assert key in initial["isolated_env"], key
    # isolated cache path, incl. convenience key
    assert initial["cache_dir"] == initial["env"]["ALPHALAB_CACHE_DIR"]
    # isolated cache lives under the per-trial temp dir, not the parent env
    parent_cache = os.environ.get("ALPHALAB_CACHE_DIR")
    assert initial["cache_dir"] != parent_cache
    # same env the record reports
    assert initial["cache_dir"] == rec.initial_state["cache_dir"]


def test_reset_verified_only_when_adapter_echoes_intended_cache_path():
    adapter = EchoCacheAdapter()

    rec = run_one(adapter=adapter)

    assert rec.reset["verified"] is True
    assert rec.reset["observed_cache_dir"] == rec.initial_state["cache_dir"]
    assert rec.reset["intended_cache_dir"] == rec.initial_state["cache_dir"]
    assert rec.reset["checked"], "record what was checked"


def test_probe_adapter_seeing_parent_cache_is_not_verified():
    parent_cache = os.environ.get("ALPHALAB_CACHE_DIR", "")
    adapter = ProbeParentCacheAdapter()

    rec = run_one(adapter=adapter)

    assert rec.reset["verified"] is False
    assert rec.reset["observed_cache_dir"] != rec.initial_state["cache_dir"]
    # not accidentally matched against the parent's cache setting
    if parent_cache:
        assert rec.reset["observed_cache_dir"] != rec.initial_state["cache_dir"]
    assert rec.reset["checked"]


def test_adapter_without_echo_is_not_verified():
    rec = run_one(adapter=SilentAdapter())

    assert rec.reset["verified"] is False
    assert rec.reset["observed_cache_dir"] is None
    assert rec.reset["checked"]
