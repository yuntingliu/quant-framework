"""Audit the grid against the immutable course sample and export a portable report."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.issue17_grid import PERIODS, designs, render, verify_bars


def performance(x):
    x = np.asarray(x, dtype=float)
    if not x.size or not np.isfinite(x).all() or np.any(x <= -1):
        raise ValueError("Invalid daily observations")
    nav = np.cumprod(1 + x)
    draw = nav / np.maximum.accumulate(np.maximum(nav, 1)) - 1
    vol = float(x.std(ddof=1)) if len(x) > 1 else 0
    return dict(
        total=float(nav[-1] - 1),
        annual=float(nav[-1] ** (252 / len(x)) - 1),
        vol=vol * np.sqrt(252),
        sharpe=float(x.mean() / vol * np.sqrt(252)) if vol else None,
        drawdown=float(draw.min()),
    )


def interval(x, length=20, n=5000):
    """Circular moving blocks of paired daily differences. Annualized arithmetic mean."""
    x = np.asarray(x, dtype=float)
    if not 1 <= length <= len(x):
        raise ValueError("Invalid block length")
    rng = np.random.default_rng(1701)
    starts = rng.integers(len(x), size=(n, (len(x) + length - 1) // length))
    idx = (starts[:, :, None] + np.arange(length)) % len(x)
    samples = x[idx.reshape(n, -1)[:, : len(x)]].mean(axis=1) * 252
    lo, hi = np.quantile(samples, [0.025, 0.975])
    return dict(mean=float(x.mean() * 252), lo=float(lo), hi=float(hi))


def load(folder):
    root = Path(__file__).resolve().parents[1]
    digest = verify_bars()
    bars = pd.read_parquet(root / "data/market/bars.parquet")
    assert not bars.duplicated(["date", "symbol"]).any()
    assert not bars.isna().any().any() and (bars[["open", "close"]] > 0).all().all()
    assert bars.symbol.nunique() == 300 and len(bars) == 363060
    assert set(bars.symbol) == set(
        json.loads((root / "data/manifest.json").read_text(encoding="utf8"))["symbols"]
    )
    calendar = sorted(bars.date.dt.strftime("%Y-%m-%d").unique())
    paths = {}
    rows = []
    for spec in designs():
        freq, rule, window, fee, slip, stage = spec
        tag = "-".join(map(str, spec))
        obj = json.loads((folder / "grid" / (tag + ".json")).read_text(encoding="utf8"))
        assert obj["bars"] == digest and tuple(obj["design"]) == spec
        assert obj["source"] == hashlib.sha256(render(*spec[:-1]).encode()).hexdigest()
        start, end = PERIODS[stage]
        dates = [v["date"] for v in obj["returns"]]
        assert dates == [d for d in calendar if start <= d <= end], tag
        x = pd.Series([v["value"] for v in obj["returns"]], index=pd.to_datetime(dates))
        m = performance(x)
        assert abs(obj["metrics"]["total_return"] - m["total"]) < 1e-10
        paths[spec] = x
        rows.append(
            dict(
                freq=freq,
                rule=rule,
                window=window
                if rule in ("momentum", "reversal")
                else (60 if rule == "lowvol" else (126 if rule == "strength" else 0)),
                fee=fee,
                slip=slip,
                stage=stage,
                tag=tag,
                run=obj["id"],
                start=start,
                end=end,
                sessions=len(x),
                executions=obj["counts"]["executions"],
                **m,
                reliable=obj["execution_reliable"],
                research_valid=obj["research_valid"],
                source_sha256=obj["source_sha256"],
                warnings=" | ".join(obj["warnings"]),
            )
        )
    return pd.DataFrame(rows), paths, digest


def main(folder):
    df, paths, digest = load(folder)
    replay = folder / "replay"

    def read(file):
        return json.loads((replay / file).read_text(encoding="utf8"))

    proof = read("verified.json")
    assert proof["bars_sha256"] == digest
    audit = pd.read_csv(folder / "signal_audit.csv")
    assert set(audit["run"]) == set(proof["ids"]) and len(audit) == 90
    assert audit[["target_match", "weights_match", "next_open", "cost_match"]].eq(True).all().all()
    assert (audit.groupby("run").size() == 30).all()
    assert not audit.duplicated(["run", "decision"]).any()
    for name, w in [("original20", 20), ("changed60", 60), ("restored20", 20)]:
        r = read(name + ".json")
        check = paths["monthly", "momentum", w, 2.5, 2, "holdout"]
        assert [v["date"] for v in r["returns"]] == check.index.strftime("%Y-%m-%d").tolist()
        np.testing.assert_allclose([v["value"] for v in r["returns"]], check, rtol=0, atol=1e-12)
    for name in ["changed", "restored"]:
        pair = read(name + "-pair.json")["version_pair"]
        assert not pair["issues"]
        if name == "restored":
            assert all(abs(v) < 1e-12 for v in pair["delta"].values())
    base = df[(df.fee == 2.5) & (df.slip == 2)]
    assert not df.tag.duplicated().any() and not df.run.duplicated().any()
    grid = df[
        (df.stage == "holdout")
        & (df.rule != "strength")
        & ((df.rule != "momentum") | (df.window == 20))
    ].copy()
    assert len(grid) == 128
    grid["combined"] = grid.fee + grid.slip
    for _, g in grid.groupby(["freq", "rule", "combined"]):
        assert g.total.max() - g.total.min() < 1e-10
    comparisons = []
    years = []
    daily = []
    for spec, x in paths.items():
        freq, rule, w, fee, slip, stage = spec
        if stage != "holdout" or (fee, slip) != (2.5, 2):
            continue
        label = "-".join(map(str, spec[:3])) if rule == "momentum" else freq + "-" + rule
        daily.append(x.rename(label))
        ref = paths[freq, "equal", 20, fee, slip, stage]
        for yr, part in x.groupby(x.index.year):
            years.append(dict(label=label, year=int(yr), **performance(part)))
        if rule == "equal":
            continue
        monthly = (1 + x).groupby(x.index.to_period("M")).prod() - (1 + ref).groupby(
            ref.index.to_period("M")
        ).prod()
        for length in (10, 20, 40):
            comparisons.append(
                dict(
                    label=label,
                    block=length,
                    **interval(x - ref, length),
                    wins=int((monthly > 1e-12).sum()),
                    losses=int((monthly < -1e-12).sum()),
                    ties=int((monthly.abs() <= 1e-12).sum()),
                )
            )
    data = pd.concat(daily, axis=1)
    assert data.notna().all().all()
    for name, table in [
        ("results", df),
        ("baseline", base),
        ("bootstrap", pd.DataFrame(comparisons)),
        ("calendar", pd.DataFrame(years)),
        ("daily", data.rename_axis("date").reset_index()),
    ]:
        table.to_csv(folder / (name + ".csv"), index=False, encoding="utf-8-sig")
    training = base[
        (base.stage == "training")
        & (base.freq == "monthly")
        & (base.rule != "equal")
        & ((base.rule != "momentum") | (base.window == 20))
    ]
    winner = training.sort_values("sharpe", ascending=False).iloc[0].rule
    assert len(training) == 4
    payload = dict(
        rows=df.to_dict("records"),
        proof=proof,
        traded=audit.groupby("window").traded.mean().to_dict(),
        years=years,
        ci=comparisons,
        winner=winner,
        dates=data.index.strftime("%Y-%m-%d").tolist(),
        daily=data.to_dict("list"),
    )
    template = Path(__file__).with_name("issue17_results.html").read_text(encoding="utf8")
    (folder / "Ashare17.html").write_text(
        template.replace("/*RESULTS*/", json.dumps(payload, allow_nan=False).replace("</", "<\\/")),
        encoding="utf8",
    )
    print(len(df), "verified runs. Selected on training Sharpe:", winner)
    print(
        base[["freq", "rule", "window", "stage", "total", "sharpe", "drawdown"]].to_string(
            index=False
        )
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("output", type=Path)
    main(cli.parse_args().output.resolve())
