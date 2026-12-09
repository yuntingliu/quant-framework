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


@pytest.mark.parametrize("weights", [None, pd.Series(dtype=float), pd.Series([np.nan], index=["000001.XSHE"])])
def test_requested_weights_cannot_be_missing(weights) -> None:
    with pytest.raises(DataValidationError, match="weights missing or incomplete"):
        normalize_rq_index_components(
            ["000001.XSHE"], index_symbol="000300.XSHG", snapshot_date="2024-06-30",
            weights=weights, require_weights=True,
        )


@pytest.mark.parametrize(
    ("dates", "valid"),
    [
        (["2024-06-28", "2024-06-28"], True),
        (["2024-06-30", "2024-06-30"], True),
        (["2024-07-01", "2024-07-01"], False),
        (["2024-06-27", "2024-06-28"], False),
        (["2024-06-28", None], False),
    ],
)
@pytest.mark.parametrize("as_series", [False, True])
def test_index_weight_effective_dates(dates, valid, as_series) -> None:
    frame = pd.DataFrame({
        "date": pd.to_datetime(dates), "order_book_id": ["000001.XSHE", "600519.XSHG"],
        "weight": [0.6, 0.4],
    }).set_index(["date", "order_book_id"])
    arguments = dict(
        index_symbol="000300.XSHG", snapshot_date="2024-06-30",
        weights=frame["weight"] if as_series else frame, require_weights=True,
    )
    if valid:
        rows = normalize_rq_index_components(["000001.XSHE", "600519.XSHG"], **arguments)
        assert rows["weight"].tolist() == pytest.approx([0.6, 0.4])
    else:
        with pytest.raises(DataValidationError, match="effective date"):
            normalize_rq_index_components(["000001.XSHE", "600519.XSHG"], **arguments)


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


class _StopAfterConstraintData(Exception):
    """Raised by the fake at the first call after the constraint-data steps."""


class _ConstraintSyncRQ:
    """Minimal RQData double for the stock research recipe, in RQData's own shapes.

    The synced universe is one bank, 000001; the benchmark also holds 600519,
    which is not synced.  Financial statements stop the run, so the test sees
    every call up to and including industry classification.
    """

    def __init__(self) -> None:
        self.industry_requests: list[list[str]] = []

    def all_instruments(self, *, type, market):  # noqa: A002 - RQData keyword
        if type != "CS":
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "order_book_id": ["000001.XSHE"],
                "symbol": ["平安银行"],
                "type": ["CS"],
                "listed_date": ["1991-04-03"],
                "de_listed_date": ["0000-00-00"],
                "status": ["Active"],
                "exchange": ["XSHE"],
            }
        )

    @staticmethod
    def _dates(start_date, end_date):
        return pd.bdate_range(start_date, end_date)

    def get_price(self, order_book_ids, *, start_date, end_date, fields=None, adjust_type, **_):
        dates = self._dates(start_date, end_date)
        index = pd.MultiIndex.from_product([order_book_ids, dates], names=["order_book_id", "date"])
        prices = {"open": 9.2, "high": 9.4, "low": 9.1, "close": 9.3}
        if fields is not None:
            return pd.DataFrame({field: prices[field] for field in fields}, index=index)
        return pd.DataFrame(
            {
                **prices,
                "volume": 1_000_000.0,
                "total_turnover": 9_300_000.0,
                "limit_up": 10.2,
                "limit_down": 8.4,
                "prev_close": 9.3,
                "num_trades": 1000.0,
            },
            index=index,
        )

    def _flags(self, order_book_ids, start_date, end_date):
        dates = self._dates(start_date, end_date)
        return pd.DataFrame(False, index=pd.Index(dates, name="date"), columns=order_book_ids)

    def is_suspended(self, order_book_ids, *, start_date, end_date, **_):
        return self._flags(order_book_ids, start_date, end_date)

    def is_st_stock(self, order_book_ids, *, start_date, end_date, **_):
        return self._flags(order_book_ids, start_date, end_date)

    def get_factor(self, order_book_ids, factor, *, start_date, end_date, **_):
        dates = self._dates(start_date, end_date)
        index = pd.MultiIndex.from_product([order_book_ids, dates], names=["order_book_id", "date"])
        return pd.DataFrame({factor: 1.0}, index=index)

    def index_components(self, index_id, *, date, **_):
        return ["000001.XSHE", "600519.XSHG"]

    def index_weights(self, index_id, *, date, **_):
        weights = pd.Series({"000001.XSHE": 0.4, "600519.XSHG": 0.6}, name="weight")
        weights.index.name = "order_book_id"
        return weights

    def get_instrument_industry(self, order_book_ids, *, source, level, date, **_):
        self.industry_requests.append(list(order_book_ids))
        codes = {"000001.XSHE": ("40", "银行"), "600519.XSHG": ("36", "食品饮料")}
        frame = pd.DataFrame(
            {
                "first_industry_code": [codes[item][0] for item in order_book_ids],
                "first_industry_name": [codes[item][1] for item in order_book_ids],
            },
            index=pd.Index(order_book_ids, name="order_book_id"),
        )
        return frame

    def get_pit_financials_ex(self, *args, **kwargs):
        raise _StopAfterConstraintData


def test_classifications_cover_benchmark_members_outside_the_synced_universe(
    tmp_path, monkeypatch
) -> None:
    from alphalab.data_sdk.v1.recipe import RQDataAPI

    fake = _ConstraintSyncRQ()
    monkeypatch.setattr(RQDataAPI, "_module", lambda _self: fake)
    source = render_builtin_recipe(
        "rq.a_share_research", start="2024-01-29", end="2024-01-31", symbols=["000001.SZ"]
    )
    source = (
        source.replace("CONSTRAINT_CLASSIFICATIONS = ()\n", 'CONSTRAINT_CLASSIFICATIONS = ("citics_2019:1",)\n')
        .replace("INDEX_WEIGHTS = False\n", "INDEX_WEIGHTS = True\n")
        .replace(
            'INDEX_SYMBOLS = ("000300.SH", "000905.SH", "000852.SH")',
            'INDEX_SYMBOLS = ("000300.SH",)',
        )
    )

    with pytest.raises(_StopAfterConstraintData):
        probe_data_recipe(source, mode="run", root=tmp_path)

    # Industry-level benchmark deviation needs the group of 600519 too, although
    # only 000001 is synchronized.
    assert fake.industry_requests
    assert all(
        set(request) == {"000001.XSHE", "600519.XSHG"} for request in fake.industry_requests
    )
    store = RuntimeStore(tmp_path)
    factors = pd.concat(pd.read_parquet(path) for path in store.catalog.files("rq.daily_factors"))
    classified = factors.loc[factors["field"].eq("citics_2019:1")]
    assert dict(zip(classified["symbol"], classified["value"])) == {"000001.SZ": 40.0, "600519.SH": 36.0}


class _ChangingMembershipRQ(_ConstraintSyncRQ):
    """600519 holds 50% of the index in January and leaves it in February."""

    def __init__(self) -> None:
        super().__init__()
        self.industry_dates: list[tuple[str, list[str]]] = []

    @staticmethod
    def _members(date) -> dict[str, float]:
        if pd.Timestamp(date) <= pd.Timestamp("2024-01-31"):
            return {"000001.XSHE": 0.5, "600519.XSHG": 0.5}
        return {"000001.XSHE": 0.5, "300059.XSHE": 0.5}

    def index_components(self, index_id, *, date, **_):
        return list(self._members(date))

    def index_weights(self, index_id, *, date, **_):
        weights = pd.Series(self._members(date), name="weight")
        weights.index.name = "order_book_id"
        return weights

    def get_instrument_industry(self, order_book_ids, *, source, level, date, **_):
        self.industry_dates.append((pd.Timestamp(date).date().isoformat(), sorted(order_book_ids)))
        codes = {
            "000001.XSHE": ("40", "银行"),
            "600519.XSHG": ("36", "食品饮料"),
            "300059.XSHE": ("41", "非银行金融"),
        }
        return pd.DataFrame(
            {
                "first_industry_code": [codes[item][0] for item in order_book_ids],
                "first_industry_name": [codes[item][1] for item in order_book_ids],
            },
            index=pd.Index(order_book_ids, name="order_book_id"),
        )


def test_classification_backfill_uses_the_membership_of_each_date(tmp_path, monkeypatch) -> None:
    from alphalab.data_sdk.v1.recipe import RQDataAPI

    fake = _ChangingMembershipRQ()
    monkeypatch.setattr(RQDataAPI, "_module", lambda _self: fake)

    def recipe(classifications: str) -> str:
        source = render_builtin_recipe(
            "rq.a_share_research", start="2024-01-02", end="2024-02-29", symbols=["000001.SZ"]
        )
        return (
            source.replace(
                "CONSTRAINT_CLASSIFICATIONS = ()\n", f"CONSTRAINT_CLASSIFICATIONS = {classifications}\n"
            )
            .replace("INDEX_WEIGHTS = False\n", "INDEX_WEIGHTS = True\n")
            .replace(
                'INDEX_SYMBOLS = ("000300.SH", "000905.SH", "000852.SH")',
                'INDEX_SYMBOLS = ("000300.SH",)',
            )
        )

    # First sync: January and February index weights, no classifications.
    with pytest.raises(_StopAfterConstraintData):
        probe_data_recipe(recipe("()"), mode="run", root=tmp_path)
    assert not fake.industry_dates
    # Second sync: classifications are enabled and backfilled from January,
    # while index components resume from their February watermark.
    with pytest.raises(_StopAfterConstraintData):
        probe_data_recipe(recipe('("citics_2019:1",)'), mode="run", root=tmp_path)

    requested = dict(fake.industry_dates)
    assert "600519.XSHG" in requested["2024-01-31"]
    assert "300059.XSHE" not in requested["2024-01-31"]
    assert "300059.XSHE" in requested["2024-02-29"]
    store = RuntimeStore(tmp_path)
    factors = pd.concat(pd.read_parquet(path) for path in store.catalog.files("rq.daily_factors"))
    january = factors.loc[
        factors["field"].eq("citics_2019:1") & factors["date"].eq(pd.Timestamp("2024-01-31"))
    ]
    assert dict(zip(january["symbol"], january["value"]))["600519.SH"] == 36.0


class _MissingJanuaryIndustryRQ(_ConstraintSyncRQ):
    """The provider returns no classification for the January month end."""

    def get_instrument_industry(self, order_book_ids, *, source, level, date, **_):
        if pd.Timestamp(date) == pd.Timestamp("2024-01-31"):
            self.industry_requests.append(list(order_book_ids))
            return pd.DataFrame(
                {"first_industry_code": [], "first_industry_name": []},
                index=pd.Index([], name="order_book_id"),
            )
        return super().get_instrument_industry(
            order_book_ids, source=source, level=level, date=date
        )


def test_an_empty_classification_snapshot_fails_the_sync(tmp_path, monkeypatch) -> None:
    from alphalab.data_sdk.v1.recipe import RQDataAPI

    fake = _MissingJanuaryIndustryRQ()
    monkeypatch.setattr(RQDataAPI, "_module", lambda _self: fake)
    source = render_builtin_recipe(
        "rq.a_share_research", start="2024-01-29", end="2024-02-02", symbols=["000001.SZ"]
    )
    source = source.replace(
        "CONSTRAINT_CLASSIFICATIONS = ()\n", 'CONSTRAINT_CLASSIFICATIONS = ("citics_2019:1",)\n'
    ).replace(
        'INDEX_SYMBOLS = ("000300.SH", "000905.SH", "000852.SH")',
        'INDEX_SYMBOLS = ("000300.SH",)',
    )

    # The sync stops at the empty snapshot instead of reaching the next step,
    # so the gap surfaces here rather than as CONSTRAINT_DATA_MISSING in a run.
    with pytest.raises(ValueError, match="no citics_2019:1 classification for 2024-01-31"):
        probe_data_recipe(source, mode="run", root=tmp_path)


@pytest.mark.parametrize("missing_weights", [None, pd.Series(dtype=float)])
def test_recipe_rejects_empty_requested_month_end_weights(tmp_path, monkeypatch, missing_weights) -> None:
    from alphalab.data_sdk.v1.recipe import RQDataAPI

    fake = _ConstraintSyncRQ()
    monkeypatch.setattr(fake, "index_weights", lambda *args, **kwargs: missing_weights)
    monkeypatch.setattr(RQDataAPI, "_module", lambda _self: fake)
    source = render_builtin_recipe(
        "rq.a_share_research", start="2024-01-29", end="2024-01-31", symbols=["000001.SZ"]
    )
    source = source.replace("INDEX_WEIGHTS = False\n", "INDEX_WEIGHTS = True\n")
    with pytest.raises(DataValidationError, match="weights missing or incomplete"):
        probe_data_recipe(source, mode="run", root=tmp_path)
