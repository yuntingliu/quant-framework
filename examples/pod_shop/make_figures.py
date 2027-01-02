"""Draw the report figures from the saved evidence.

    python -m examples.pod_shop.make_figures
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.patches import FancyBboxPatch
from matplotlib.ticker import PercentFormatter

from alphalab.pods.library import FOUNDING_PODS

HERE = Path(__file__).parent
EVIDENCE, FIGURES = HERE / "evidence", HERE / "figures"
INK, MUTED, GRID, BLUE, ORANGE = "#191919", "#666666", "#e4e4e4", "#2059c4", "#ed8a1c"
NAMES = {spec.id: spec.name for spec in FOUNDING_PODS}
SPLIT = pd.Timestamp("2025-01-01")

plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9, "axes.edgecolor": "#bbbbbb",
                     "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED,
                     "axes.spines.top": False, "axes.spines.right": False, "text.color": INK,
                     "axes.titlesize": 10, "axes.titlelocation": "left", "axes.titleweight": "bold"})


def read(path: str) -> dict:
    return json.loads((EVIDENCE / path).read_text(encoding="utf-8"))


def signed(value: float) -> str:
    return f"{value + 0.0:+.1f}" if abs(value) >= 0.05 else "0.0"


def save(figure: plt.Figure, name: str) -> None:
    FIGURES.mkdir(exist_ok=True)
    figure.savefig(FIGURES / f"{name}.png", dpi=200, bbox_inches="tight", facecolor="white")
    plt.close(figure)


def tidy(axis: plt.Axes, which: str = "y") -> None:
    axis.grid(axis=which, color=GRID, lw=0.8)
    axis.set_axisbelow(True)


def architecture() -> None:
    figure, axis = plt.subplots(figsize=(9.2, 3.9))
    axis.set(xlim=(0, 100), ylim=(0, 46))
    axis.axis("off")
    boxes = {
        "agent": (1, 32, 20, 11, "AI agent", "proposes a new pod"),
        "gate": (1, 12, 20, 11, "Hiring test", "fixed checks, no money"),
        "pods": (27, 22, 20, 11, "Ten pods", "AlphaLab SDK strategies\nin AlphaLab's own engine"),
        "desk": (53, 33, 20, 11, "Central desk", "locked rules decide\neach pod's share"),
        "book": (53, 12, 20, 11, "One trading book", "swaps opposite orders,\ncharges each pod its cost"),
        "lab": (79, 33, 20, 11, "Lie detector", "fake pods with\nknown skill"),
        "screen": (79, 12, 20, 11, "Trading floor", "workstation screen\nand agent answers"),
    }
    for key, (x, y, w, h, title, text) in boxes.items():
        core = key in {"desk", "book"}
        axis.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=1.2", lw=1.2,
                                      fc="#e9effb" if core else "white", ec=BLUE if core else "#9a9a9a"))
        axis.text(x + w / 2, y + h - 2.6, title, ha="center", va="center", weight="bold", fontsize=9.5)
        axis.text(x + w / 2, y + (h - 4) / 2, text, ha="center", va="center", color=MUTED, fontsize=7.4)

    def arrow(start, end, label="", at=None, ha="center"):
        axis.annotate("", end, start, arrowprops={"arrowstyle": "-|>", "color": "#777777", "lw": 1.2,
                                                  "shrinkA": 0, "shrinkB": 0})
        if label:
            axis.text(*at, label, color=MUTED, fontsize=7.8, ha=ha, va="center")

    arrow((11, 32), (11, 23), "user approves", (12, 27.5), "left")
    arrow((21, 17.5), (31, 22), "waiting list", (26.5, 17.3), "left")
    arrow((47, 30), (53, 37), "past results", (49.5, 36.5), "right")
    arrow((47, 25), (53, 18.5), "wanted trades", (49.5, 19.3), "right")
    arrow((63, 33), (63, 23), "shares", (64, 28), "left")
    arrow((79, 38.5), (73, 38.5), "marks", (76, 40.3))
    arrow((73, 17.5), (79, 17.5), "ledger", (76, 19.3))
    axis.text(50, 3.5, "Rules are chosen on simulated funds, locked with file hashes, then tested once on 2025–2026.",
              ha="center", color=MUTED, fontsize=8.5)
    save(figure, "architecture")


def lie_detector() -> None:
    levels = read("lab/summary.json")["levels"]
    labels = [name.capitalize() for name in levels]
    figure, axes = plt.subplots(1, 2, figsize=(9.2, 2.9), layout="constrained")
    y = range(len(levels))
    money = [item["money_with_skill"]["desk"] for item in levels.values()]
    axes[0].barh(y, money, height=0.5, color=BLUE)
    axes[0].axvline(0.375, color=INK, lw=1.2, ls=(0, (5, 3)))
    axes[0].text(0.385, -0.62, "Equal split: 37.5%", fontsize=8, color=MUTED)
    for i, value in enumerate(money):
        axes[0].text(value + 0.01, i, f"{value:.0%}", va="center")
    axes[0].set(title="Money the desk gave to skilled pods", xlim=(0, 0.9))
    gains = [item["desk_gain"] for item in levels.values()]
    errors = [1.96 * item["desk_gain_error"] for item in levels.values()]
    axes[1].barh(y, gains, height=0.5, color=BLUE, xerr=errors, error_kw={"ecolor": INK, "lw": 1, "capsize": 3})
    axes[1].axvline(0, color=INK, lw=1)
    for i, (value, error) in enumerate(zip(gains, errors)):
        axes[1].text(max(value, 0) + error + 0.0006, i, f"{value:+.2%}", va="center")
    axes[1].set(title="Desk's yearly gain over an equal split", xlim=(-0.004, 0.021))
    for axis, places in zip(axes, (0, 1)):
        axis.set_yticks(list(y), labels)
        axis.set_ylim(2.6, -0.85)
        axis.tick_params(axis="y", colors=INK, length=0)
        axis.xaxis.set_major_formatter(PercentFormatter(1, decimals=places))
        tidy(axis, "x")
    save(figure, "lie_detector")


def two_results() -> None:
    fund = pd.read_csv(EVIDENCE / "holdout" / "fund_equity.csv", index_col="date", parse_dates=True)
    figure, axis = plt.subplots(figsize=(9.2, 3.3), layout="constrained")
    lines = ((fund.desk / fund.equal - 1, BLUE, "Desk against\nequal split"),
             (fund.equal / fund.separate - 1, ORANGE, "Shared book against\nseparate accounts"))
    for series, color, label in lines:
        axis.plot(series.index, series, color=color, lw=1.8)
        axis.text(series.index[-1] + pd.Timedelta(days=12), series.iloc[-1], f"{label} {series.iloc[-1]:+.1%}",
                  color=color, va="center", fontsize=8.5, weight="bold")
    axis.axhline(0, color=INK, lw=0.9)
    axis.axvline(SPLIT, color=MUTED, lw=1.1, ls=(0, (5, 3)))
    axis.text(SPLIT + pd.Timedelta(days=10), 0.083, "Unseen data", color=MUTED, fontsize=8.5)
    axis.set(title="Total gain since January 2022", ylim=(-0.09, 0.095),
             xlim=(fund.index[0], fund.index[-1] + pd.Timedelta(days=330)))
    axis.set_yticks([-0.08, -0.04, 0, 0.04, 0.08])
    axis.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    axis.xaxis.set_major_locator(matplotlib.dates.YearLocator())
    axis.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%Y"))
    tidy(axis)
    save(figure, "two_results")


def reversal() -> None:
    explore = read("explore/summary.json")
    pods, favourites = explore["swap"]["pods"], explore["hidden_bet"]["favourites"]
    figure, axis = plt.subplots(figsize=(6.6, 4.3), layout="constrained")

    def spread(values: dict[str, float], gap: float = 0.17) -> dict[str, float]:
        placed, previous = {}, -99.0
        for name, value in sorted(values.items(), key=lambda item: item[1]):
            previous = placed[name] = max(value, previous + gap)
        return placed

    left = spread({name: item["before"] for name, item in pods.items()})
    right = spread({name: item["after"] for name, item in pods.items()})
    for name, item in pods.items():
        chosen = name in favourites
        color = BLUE if chosen else "#a8a8a8"
        axis.plot([0, 1], [item["before"], item["after"]], color=color, lw=2.2 if chosen else 1.3,
                  marker="o", ms=5 if chosen else 4, zorder=3 if chosen else 2)
        style = {"va": "center", "fontsize": 8.5, "color": BLUE if chosen else MUTED,
                 "weight": "bold" if chosen else "normal"}
        axis.text(-0.04, left[name], f"{NAMES[name]} {signed(item['before'])}", ha="right", **style)
        axis.text(1.04, right[name], f"{signed(item['after'])} {NAMES[name]}", ha="left", **style)
    axis.plot([0, 1], [0, 0], color=INK, lw=0.8, zorder=1)
    axis.set(xlim=(-0.6, 1.6), title="Skill of each pod (blue: the desk's three favourites)")
    axis.set_xticks([0, 1], ["2022–2024, seen", "2025–2026, unseen"])
    axis.tick_params(axis="x", colors=INK, length=0)
    axis.set_yticks([])
    axis.spines["left"].set_visible(False)
    save(figure, "reversal")


def main() -> None:
    for draw in (architecture, lie_detector, two_results, reversal):
        draw()
    print(f"Wrote figures to {FIGURES}")


if __name__ == "__main__":
    main()
