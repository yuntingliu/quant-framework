"""Acquisition and quality rules for portfolio-constraint data (contract 14.4)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from alphalab.data_sdk.v1 import normalize_rq_index_components, normalize_rq_instrument_industry
from alphalab.dataio import DataValidationError
from alphalab.dataio.quality import validate_dataset
from alphalab.dataio.recipes import probe_data_recipe, render_builtin_recipe
from alphalab.dataio.runtime import RuntimeStore


def _rq_industry(level_columns: dict[str, list]) -> pd.DataFrame:
    """Shape of ``rq.get_instrument_industry``: indexed by order_book_id."""

    frame = pd.DataFrame(level_columns, index=["000001.XSHE", "600519.XSHG", "300059.XSHE"])
    frame.index.name = "order_book_id"
    return frame


def test_industry_codes_become_dated_daily_factor_rows() -> None:
    raw = _rq_industry(
        {
            "first_industry_code": ["40", "36", None],
            "first_industry_name": ["银行", "食品饮料", None],
        }
    )

    rows = normalize_rq_instrument_industry(
        raw, classification="citics_2019:1", snapshot_date="2024-06-28"
    )

    assert list(rows.columns) == ["date", "symbol", "field", "value"]
    assert rows["date"].eq(pd.Timestamp("2024-06-28")).all()
    assert rows["field"].eq("citics_2019:1").all()
    # The unclassified security is omitted rather than given an invented group.
    assert dict(zip(rows["symbol"], rows["value"])) == {"000001.SZ": 40.0, "600519.SH": 36.0}


def test_industry_level_selects_the_matching_code_column() -> None:
    raw = _rq_industry(
        {
            "first_industry_code": ["40", "36", "41"],
            "second_industry_code": ["4010", "3620", "4130"],
        }
    )

    rows = normalize_rq_instrument_industry(
        raw, classification="citics_2019:2", snapshot_date="2024-06-28"
    )

    assert sorted(rows["value"]) == [3620.0, 4010.0, 4130.0]


@pytest.mark.parametrize("classification", ["citics_2019", "citics_2019:4", ":1"])
def test_industry_classification_identifier_is_validated(classification: str) -> None:
    with pytest.raises(ValueError):
        normalize_rq_instrument_industry(
            _rq_industry({"first_industry_code": ["40", "36", "41"]}),
            classification=classification,
            snapshot_date="2024-06-28",
        )


def test_industry_response_without_the_level_column_is_rejected() -> None:
    with pytest.raises(DataValidationError):
        normalize_rq_instrument_industry(
            _rq_industry({"first_industry_code": ["40", "36", "41"]}),
            classification="citics_2019:3",
            snapshot_date="2024-06-28",
        )


def _rq_weights(values: dict[str, float]) -> pd.Series:
    """Shape of ``rq.index_weights``: fractions indexed by order_book_id."""

    series = pd.Series(values, name="weight")
    series.index.name = "order_book_id"
    return series


def test_index_components_keep_their_shape_without_weights() -> None:
    rows = normalize_rq_index_components(
        ["000001.XSHE", "600519.XSHG"], index_symbol="000300.XSHG", snapshot_date="2024-06-28"
    )

    assert list(rows.columns) == ["date", "index_symbol", "symbol"]


def test_index_weights_join_members_as_fractions() -> None:
    rows = normalize_rq_index_components(
        ["000001.XSHE", "600519.XSHG", "300059.XSHE"],
        index_symbol="000300.XSHG",
        snapshot_date="2024-06-28",
        weights=_rq_weights({"000001.XSHE": 0.6, "600519.XSHG": 0.4}),
    )

    assert rows["index_symbol"].eq("000300.SH").all()
    weights = dict(zip(rows["symbol"], rows["weight"]))
    assert weights["000001.SZ"] == pytest.approx(0.6)
    assert weights["600519.SH"] == pytest.approx(0.4)
    # A member without a provider weight is left missing, never filled.
    assert np.isnan(weights["300059.SZ"])


def test_index_weights_accept_the_range_response_frame() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-06-28", "2024-06-28"]),
            "order_book_id": ["000001.XSHE", "600519.XSHG"],
            "weight": [0.6, 0.4],
        }
    ).set_index(["date", "order_book_id"])

    rows = normalize_rq_index_components(
        ["000001.XSHE", "600519.XSHG"],
        index_symbol="000300.XSHG",
        snapshot_date="2024-06-28",
        weights=frame,
    )

    assert rows["weight"].tolist() == pytest.approx([0.6, 0.4])


def test_duplicate_index_weights_are_rejected() -> None:
    weights = pd.Series([0.5, 0.5], index=["000001.XSHE", "000001.XSHE"], name="weight")

    with pytest.raises(DataValidationError):
        normalize_rq_index_components(
            ["000001.XSHE"],
            index_symbol="000300.XSHG",
            snapshot_date="2024-06-28",
            weights=weights,
        )


def _write_components(tmp_path, weights: list[float]) -> None:
    RuntimeStore(tmp_path).write(
        "rq.index_components",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2024-06-14", "2024-06-30", "2024-06-30", "2024-06-30"]),
                "index_symbol": ["000300.SH"] * 4,
                "symbol": ["000001.SZ", "000001.SZ", "600519.SH", "300059.SZ"],
                "weight": [np.nan, *weights],
            }
        ),
    )


def _weight_issues(tmp_path) -> set[str]:
    report = validate_dataset("rq.index_components", tmp_path)
    return {issue["code"] for issue in report["issues"]} & {
        "invalid_index_weights",
        "missing_index_weights",
        "index_weight_sum",
    }


def test_complete_month_end_weights_pass_quality(tmp_path) -> None:
    _write_components(tmp_path, [0.5, 0.3, 0.2])

    # The unweighted mid-month membership snapshot is not a weighted snapshot.
    assert _weight_issues(tmp_path) == set()


def test_weight_sum_outside_the_band_is_a_quality_issue(tmp_path) -> None:
    _write_components(tmp_path, [0.5, 0.3, 0.1])

    assert _weight_issues(tmp_path) == {"index_weight_sum"}


def test_unweighted_member_of_a_weighted_snapshot_is_a_quality_issue(tmp_path) -> None:
    _write_components(tmp_path, [0.7, 0.3, np.nan])

    assert _weight_issues(tmp_path) == {"missing_index_weights"}


def test_negative_weights_are_a_quality_issue(tmp_path) -> None:
    _write_components(tmp_path, [1.1, 0.1, -0.2])

    assert "invalid_index_weights" in _weight_issues(tmp_path)


def test_monthly_classification_fields_are_exempt_from_the_daily_gap_check(tmp_path) -> None:
    store = RuntimeStore(tmp_path)
    store.write(
        "rq.bars",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-01-02", "2025-01-03"]),
                "symbol": ["000001.SZ", "000001.SZ"],
                "close": [10.0, 10.1],
            }
        ),
    )
    store.write(
        "rq.daily_factors",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-01-02", "2025-01-03", "2025-01-02"]),
                "symbol": ["000001.SZ", "000001.SZ", "000001.SZ"],
                "field": ["market_cap", "market_cap", "citics_2019:1"],
                "value": [1.0, 1.1, 40.0],
            }
        ),
    )

    report = validate_dataset(
        "rq.daily_factors",
        tmp_path,
        start_date="2025-01-02",
        as_of_date="2025-01-03",
        fail_on_gap=True,
    )

    assert report["metrics"]["field_key_coverage"]["citics_2019:1"] == 0.5
    assert "factor_key_gap" not in {issue["code"] for issue in report["issues"]}


def _research_recipe(*, classifications: str = "()", weights: str = "False") -> str:
    source = render_builtin_recipe(
        "rq.a_share_research", start="2024-01-01", end="2024-06-30", symbols=["000001.SZ"]
    )
    assert "CONSTRAINT_CLASSIFICATIONS = ()\n" in source
    assert "INDEX_WEIGHTS = False\n" in source
    return source.replace(
        "CONSTRAINT_CLASSIFICATIONS = ()\n", f"CONSTRAINT_CLASSIFICATIONS = {classifications}\n"
    ).replace("INDEX_WEIGHTS = False\n", f"INDEX_WEIGHTS = {weights}\n")


def _planned_operations(source: str, tmp_path) -> set[tuple[str, str]]:
    result = probe_data_recipe(source, mode="plan", root=tmp_path)
    return {(item["dataset"], item["operation"]) for item in result["planned"]}


def test_research_recipe_syncs_no_constraint_data_by_default(tmp_path) -> None:
    operations = _planned_operations(_research_recipe(), tmp_path)

    assert ("rq.index_components", "rq.index_weights") not in operations
    assert ("rq.daily_factors", "rq.get_instrument_industry") not in operations


def test_research_recipe_plans_constraint_data_when_enabled(tmp_path) -> None:
    operations = _planned_operations(
        _research_recipe(classifications='("citics_2019:1",)', weights="True"), tmp_path
    )

    assert ("rq.index_components", "rq.index_weights") in operations
    assert ("rq.daily_factors", "rq.get_instrument_industry") in operations
