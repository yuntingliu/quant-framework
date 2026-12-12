"""Isolated temporary trial directories, synthetic fixture seeding, and reset verification."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from .models import _REPO_ROOT, Task


def _hash_directory(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(rel)
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _seed_synthetic_fixture(runtime_dir: Path, fixture_id: str) -> None:
    """Populate deterministic runtime parquet partitions for standalone CI execution."""
    n_symbols = 40 if fixture_id == "research-small" else 8
    n_sessions = 120 if fixture_id == "research-small" else 90
    all_dates = pd.bdate_range(end="2025-05-07", periods=n_sessions)
    symbols = [f"{600000 + i:06d}.SH" if i % 2 == 0 else f"{i + 1:06d}.SZ" for i in range(n_symbols)]

    inst_df = pd.DataFrame({
        "snapshot_date": [all_dates[-1]] * len(symbols),
        "symbol": symbols,
        "order_book_id": symbols,
        "asset_type": ["CS"] * len(symbols),
        "listed_date": [pd.Timestamp("2015-01-05")] * len(symbols),
        "de_listed_date": [pd.NaT] * len(symbols),
    })

    bar_dates = all_dates[:-15] if fixture_id == "stale-small" else all_dates
    rows = []
    paused_rows = []
    factor_rows = []
    for d_idx, dt in enumerate(bar_dates):
        for s_idx, sym in enumerate(symbols):
            base = 10.0 + s_idx * 0.5 + d_idx * 0.03
            paused_rows.append({"date": dt, "symbol": sym, "paused": False})
            factor_rows.append({"date": dt, "symbol": sym, "pe_ratio": 15.0 + s_idx * 0.2, "turnover": 0.02})
            # Plant deterministic 30-session bar gap for bar-gap-small on 600000.SH while keeping daily_factors.
            if fixture_id == "bar-gap-small" and sym == "600000.SH" and pd.Timestamp("2025-01-30") <= dt <= pd.Timestamp("2025-03-12"):
                continue
            rows.append({
                "date": dt,
                "symbol": sym,
                "open": base,
                "high": base * 1.02,
                "low": base * 0.98,
                "close": base * 1.01,
                "raw_open": base,
                "raw_high": base * 1.02,
                "raw_low": base * 0.98,
                "raw_close": base * 1.01,
                "volume": 100000.0 + d_idx * 100.0,
                "total_turnover": (100000.0 + d_idx * 100.0) * base,
            })

    targets = [
        ("rq/instruments/instruments.parquet", inst_df),
        ("rq/bars/bars.parquet", pd.DataFrame(rows)),
        ("rq/market_state/paused/paused.parquet", pd.DataFrame(paused_rows)),
        ("rq/daily_factors/daily_factors.parquet", pd.DataFrame(factor_rows)),
    ]
    for rel, frame in targets:
        dest = runtime_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(dest, index=False)


class ResetManager:
    """Creates isolated temp directories with restored fixtures and tracks cleanup."""

    def __init__(self, benchmark_root: Optional[Path] = None):
        self._tmpdirs: List[str] = []
        self._benchmark_root = Path(benchmark_root) if benchmark_root is not None else (_REPO_ROOT / "benchmark")

    def create_isolated_env(
        self,
        task: Optional[Task] = None,
        *,
        model_profile: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, str]:
        td = tempfile.mkdtemp(prefix="alphalab_cmp_")
        self._tmpdirs.append(td)
        env = {
            "ALPHALAB_RUNTIME_DIR": os.path.join(td, "runtime"),
            "ALPHALAB_APP_DATA_DIR": os.path.join(td, "app"),
            "ALPHALAB_CACHE_DIR": os.path.join(td, "cache"),
            "CONEXUS_LOCAL_ROOT": os.path.join(td, "conexus_local"),
            "ALPHALAB_MODEL_PROVIDERS_FILE": os.path.join(td, "runtime", "conexus", "secrets", "model-providers.json"),
        }
        for key in ("ALPHALAB_RUNTIME_DIR", "ALPHALAB_APP_DATA_DIR", "ALPHALAB_CACHE_DIR", "CONEXUS_LOCAL_ROOT"):
            os.makedirs(env[key], exist_ok=True)
        os.makedirs(os.path.dirname(env["ALPHALAB_MODEL_PROVIDERS_FILE"]), exist_ok=True)

        settings: Dict[str, Any] = {"version": 1, "profiles": [], "active_id": None}
        if model_profile is not None:
            settings["profiles"] = [dict(model_profile)]
            settings["active_id"] = model_profile.get("id", "benchmark")
        with open(env["ALPHALAB_MODEL_PROVIDERS_FILE"], "w", encoding="utf-8") as handle:
            json.dump(settings, handle)

        runtime_path = Path(env["ALPHALAB_RUNTIME_DIR"])
        fixture_id = (task.environment.get("fixture") if task else None) or "clean-small"
        fixture_src = self._benchmark_root / "data" / fixture_id
        if fixture_src.is_dir():
            shutil.copytree(fixture_src, runtime_path, dirs_exist_ok=True)
        else:
            _seed_synthetic_fixture(runtime_path, fixture_id)

        env["_fixture_id"] = fixture_id
        env["_initial_data_hash"] = _hash_directory(runtime_path)
        return env

    def verify_env(self, env: Dict[str, str]) -> bool:
        required_dirs = ("ALPHALAB_RUNTIME_DIR", "ALPHALAB_APP_DATA_DIR", "ALPHALAB_CACHE_DIR", "CONEXUS_LOCAL_ROOT")
        if not all(Path(env[k]).is_dir() for k in required_dirs):
            return False
        providers = Path(env["ALPHALAB_MODEL_PROVIDERS_FILE"])
        if not providers.is_file():
            return False
        return bool(env.get("_initial_data_hash"))

    def cleanup(self) -> None:
        for td in self._tmpdirs:
            shutil.rmtree(td, ignore_errors=True)
        self._tmpdirs = []
