from __future__ import annotations

import json
import re

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from alphalab.pods import admission
from alphalab.pods.contracts import DeskRules
from alphalab.pods.library import PodSpec
from alphalab.pods.tools import ExplainRequest, InterviewRequest, explain, read_evidence, reason
from alphalab.strategy.repository import StrategyRepository
from alphalab.tools.data import create_data_tool_registry
from apps.api.main import app

from .helpers import random_bars


@pytest.fixture(scope="module")
def evidence():
    return read_evidence()


def test_published_numbers_are_consistent(evidence):
    json.dumps(evidence, allow_nan=False)
    fund = evidence["fund"]
    length = len(fund["dates"])
    assert all(len(v) == length for group in ("equity", "pod_paths", "desk_money")
               for v in fund[group].values())
    money = np.array(list(fund["desk_money"].values()))
    np.testing.assert_allclose(money.sum(axis=0), 1, atol=0.006)
    for meeting in fund["meetings"]:
        assert sum(pod["share"] for pod in meeting["pods"]) == pytest.approx(1, abs=0.001)
    assert len(evidence["predictions"]) == 5
    assert all(sum(pod["skilled"] for pod in item["pods"]) == 3 for item in evidence["game"])


def test_the_failure_is_published_not_hidden(evidence):
    assert evidence["periods"]["unseen"]["versus_equal"]["desk"]["gain"] < 0
    assert "wrong way" in evidence["warning"]


def test_explain_uses_the_last_meeting_and_nothing_later(evidence):
    answer = explain(ExplainRequest(as_of="2024-12-31", pod="quiet"))
    assert answer["meeting"] == "2024-12-27"
    row = answer["pods"][0]
    assert row["share"] == pytest.approx(0.4)
    assert "more than an equal split" in row["reason"]
    with pytest.raises(ValueError, match="first met"):
        explain(ExplainRequest(as_of="2021-01-01"))
    with pytest.raises(ValueError, match="Unknown pod"):
        explain(ExplainRequest(pod="astrology"))


@pytest.mark.parametrize("status, words", [
    ("waiting", "too little history"), ("benched", "Benched"), ("warned", "Halved")])
def test_reasons_cover_every_status(status, words):
    row = {"share": 0.1, "status": status, "drawdown": 1.7, "measured_skill": -0.5,
           "doubted_skill": -0.2, "seat_size": 2}
    assert words in reason(row, 0.1)


def test_interview_needs_consent_and_a_safe_name():
    with pytest.raises(ValidationError):
        InterviewRequest(project_id="ok-name")
    with pytest.raises(ValidationError):
        InterviewRequest(project_id="../etc", confirm_python_execution=True)
    names = {spec["name"] for spec in create_data_tool_registry().list_specs()} if hasattr(
        create_data_tool_registry(), "list_specs") else set(create_data_tool_registry()._tools)
    assert {"fund.evidence", "fund.explain", "fund.interview", "fund.build"} <= names


@pytest.mark.parametrize("payload, status", [
    ({"as_of": "2024-12-31"}, 200), ({"as_of": "yesterday"}, 422), ({"surprise": 1}, 422),
    ({"pod": "astrology"}, 422)])
def test_api_answers_bad_requests_with_a_reason(payload, status):
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/api/agent/data-tools/fund.explain/invoke", json={"input": payload})
    assert response.status_code == status


def test_custom_validator_errors_are_422_not_500():
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/api/agent/data-tools/data.plan_sync/invoke", json={"input": {"symbols": []}})
    assert response.status_code == 422
    assert "must not be empty" in response.text


class SmallEngine:
    """Enough of a DataEngine to interview a pod on generated prices."""

    def __init__(self) -> None:
        self.bars = random_bars(5, days=320, stocks=12).assign(
            volume=1e8, amount=1e10)
        self.bars["high"] = self.bars[["open", "close"]].max(axis=1)
        self.bars["low"] = self.bars[["open", "close"]].min(axis=1)
        self.symbols = sorted(self.bars["symbol"].unique())

    def get_symbols(self, *_args, **_kwargs):
        return self.symbols

    def get_bars(self, symbols=None, start=None, end=None, **_kwargs):
        return self.bars.loc[self.bars["date"].between(pd.Timestamp(start), pd.Timestamp(end))].reset_index(drop=True)

    def get_instruments(self, _day=None):
        return pd.DataFrame({"snapshot_date": self.bars["date"].min(), "symbol": self.symbols,
                             "asset_type": "CS", "listed_date": self.bars["date"].min()})


def interview(tmp_path, body, colleagues=None, costs=None):
    engine = SmallEngine()
    dates = engine.bars["date"].drop_duplicates()
    source = PodSpec("candidate", "Candidate", "A test idea.", body).source.replace(
        "holdings: int = 30", "holdings: int = 4").replace(repr(0.98 / 30), "0.24")
    repository = StrategyRepository(tmp_path / "pods.db")
    if colleagues is None:
        colleagues = pd.DataFrame({"other": np.random.default_rng(1).normal(0, 0.01, len(dates))}, index=dates)
    try:
        repository.create_project("candidate", name="Candidate", source=source,
                                  settings={"lookback_days": 10})
        return admission.interview(
            repository, "candidate", engine, colleagues, f"{dates.iloc[0]:%Y-%m-%d}",
            f"{dates.iloc[-1]:%Y-%m-%d}", DeskRules(), costs)
    finally:
        repository.close()


CALM = """
close = context.history("close", window=11)
return -close.pct_change(fill_method=None).std()
"""


def failed(result) -> set[str]:
    return {item["check"] for item in result["checks"] if not item["passed"]}


def test_an_original_pod_reaches_the_waiting_list_without_money(tmp_path):
    result = interview(tmp_path, CALM)
    assert result["verdict"] == "waiting list" and not failed(result)
    assert result["money_given"] == 0
    assert abs(result["record"]["doubted_skill"]) < abs(result["record"]["measured_skill"])


def test_a_renamed_copy_is_rejected(tmp_path, tmp_path_factory):
    first = {}
    original = admission.run_alone

    def spy(*args, **kwargs):
        frame = original(*args, **kwargs)
        first.setdefault("returns", frame["candidate"])
        return frame

    admission.run_alone = spy
    try:
        interview(tmp_path, CALM)
    finally:
        admission.run_alone = original
    twin = pd.DataFrame({"twin": first["returns"]})
    result = interview(tmp_path_factory.mktemp("twin"), CALM, colleagues=twin)
    assert result["verdict"] == "reject" and failed(result) == {"not a copycat"}


def test_a_pod_that_changes_its_past_is_rejected(tmp_path, monkeypatch):
    """Simulate a leak: the engine returns different early choices once later data exists."""

    original = admission.run_strategy_backtest
    calls = []

    def leaking(*args, **kwargs):
        run = original(*args, **kwargs)
        calls.append(run)
        if len(calls) == 1:
            symbols = list(run.executions[0]["target_weights"])
            run.executions[0]["target_weights"].pop(symbols[0])
        return run

    monkeypatch.setattr(admission, "run_strategy_backtest", leaking)
    result = interview(tmp_path, CALM)
    assert "cannot see the future" in failed(result)
    assert re.match(r"1 of \d+", next(c["found"] for c in result["checks"] if c["check"] == "cannot see the future"))
