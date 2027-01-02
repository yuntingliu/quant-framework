"""Pod Shop tools for the AlphaLab registry, the agent and the workstation.

All are read-only. The agent can propose a pod and explain the desk; it cannot move money.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from alphalab.tools.data import ToolRegistry

EVIDENCE = Path(__file__).with_name("evidence.json")
BUILD_WAIT = 150.0


class EvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExplainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                              description="Explain the last desk meeting on or before this day")
    pod: str | None = Field(default=None, max_length=40, description="Limit the answer to one pod")


class InterviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]+$",
                            description="Saved AlphaLab strategy project to test as a new pod")
    confirm_python_execution: Literal[True] = Field(
        description="Must be true: the interview runs the project's own Python")


class BuildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_ids: list[str] = Field(
        min_length=2, max_length=10,
        description="Saved strategy project ids, plus ready-made pods such as 'ready:value'")
    start: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    end: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    confirm_python_execution: Literal[True] = Field(
        description="Must be true: building the fund runs each strategy's own Python")


@lru_cache(maxsize=1)
def _load(stamp: float) -> dict[str, Any]:
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))


def read_evidence(_request: EvidenceRequest | None = None) -> dict[str, Any]:
    return _load(EVIDENCE.stat().st_mtime)


def explain(request: ExplainRequest) -> dict[str, Any]:
    evidence = read_evidence()
    meetings = evidence["fund"]["meetings"]
    day = request.as_of or meetings[-1]["date"]
    held = [item for item in meetings if item["date"] <= day]
    if not held:
        raise ValueError(f"The desk first met on {meetings[0]['date']}")
    meeting = held[-1]
    names = {item["id"]: item["name"] for item in evidence["pods"]}
    rows = meeting["pods"]
    if request.pod is not None:
        rows = [row for row in rows if row["pod"] == request.pod]
        if not rows:
            raise ValueError(f"Unknown pod {request.pod!r}. Pods: {', '.join(names)}")
    equal = 1 / len(names)
    return {
        "meeting": meeting["date"], "rules": evidence["rules"],
        "pods": [row | {"name": names[row["pod"]], "reason": reason(row, equal)} for row in rows],
        "warning": evidence["warning"],
    }


def reason(row: dict[str, Any], equal: float) -> str:
    """One plain sentence for why a pod got its share."""

    share = f"{row['share']:.0%} of the fund"
    if row["status"] == "waiting":
        return f"{share}: too little history to judge, so money is split equally."
    if row["status"] == "benched":
        return (f"Benched: it fell {row['drawdown']:.1f} times its normal yearly swing below its "
                "own peak.")
    lean = "more than" if row["share"] > equal * 1.05 else "less than" if row["share"] < equal * 0.95 else "about"
    text = (f"{share}, {lean} an equal split. Measured skill {row['measured_skill']:+.2f}, "
            f"{row['doubted_skill']:+.2f} after doubting a short record.")
    if row["seat_size"] > 1:
        text += f" It shares a seat with {row['seat_size'] - 1} pod(s) that move like it."
    if row["status"] == "warned":
        text += " Halved, because it is close to its loss limit."
    return text


def run_interview(request: InterviewRequest) -> dict[str, Any]:
    # The unseen years stay out of hiring, or repeated applications would wear them out.
    from alphalab.dataio import create_default_engine
    from alphalab.strategy.repository import StrategyRepository

    from .admission import interview
    from .study import SPLIT, START, chosen_rules

    evidence = read_evidence()
    history = evidence["colleagues"]
    colleagues = pd.DataFrame(history["returns"], index=pd.to_datetime(history["dates"]))
    repository = StrategyRepository()
    try:
        if repository.get_project(request.project_id, include_source=False) is None:
            raise ValueError(f"No saved strategy project called {request.project_id!r}")
        return interview(repository, request.project_id, create_default_engine(), colleagues,
                         START, SPLIT, chosen_rules())
    finally:
        repository.close()


def run_build(request: BuildRequest) -> dict[str, Any]:
    """Build a fund, or say how far it is. Asking again for the same fund continues the same run."""

    from .runs import RUNS, submit
    from .study import END, START

    run = submit(request.strategy_ids, request.start or START, request.end or END)
    run = RUNS.get(run["id"], BUILD_WAIT) or run
    if run["status"] == "failed":
        raise ValueError(run["error"])
    if run["status"] != "succeeded":
        return {"status": run["status"], "finished_strategies": run["done"], "of": run["total"],
                "next": "Send the same request again to keep waiting. It does not start over."}
    # The daily paths are for the screen's chart and would only fill the agent's context.
    return {"status": "succeeded",
            **{key: value for key, value in run["result"].items() if key != "paths"}}


def register_pod_tools(registry: ToolRegistry) -> None:
    from alphalab.tools.data import ToolSpec

    registry.register(ToolSpec(
        "fund.evidence",
        "Return the frozen Pod Shop results: every pod, desk meeting, fund comparison and lie-detector test.",
        EvidenceRequest, read_evidence))
    registry.register(ToolSpec(
        "fund.explain",
        "Explain why the desk gave each pod its share at one meeting, in numbers and plain words.",
        ExplainRequest, explain))
    registry.register(ToolSpec(
        "fund.interview",
        "Test a saved strategy project as a new pod: hidden-future check, copycat check, costs and "
        "doubted skill on 2022-2024 data. Gives no money and changes nothing.",
        InterviewRequest, run_interview))
    registry.register(ToolSpec(
        "fund.build",
        "Run two to ten saved strategies or ready-made pods as one fund on past data: which are "
        "copies, trading avoided, and an equal split against the desk. Changes nothing.",
        BuildRequest, run_build))


__all__ = ["BuildRequest", "EvidenceRequest", "ExplainRequest", "InterviewRequest", "explain", "read_evidence",
           "reason", "register_pod_tools", "run_build", "run_interview"]
