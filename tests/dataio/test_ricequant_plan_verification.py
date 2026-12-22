"""Exercise the live verification command with an isolated fake vendor, including spawned workers."""

from datetime import date

import pandas as pd
import pytest

from scripts.verify_ricequant_plan import execute, expected_prices

# Loaded only from the test's temporary directory, including in Windows spawn children.
FAKE_VENDOR = """
import pandas as pd

def init(username, password, address, lazy=False):
    assert username == "offline-user" and password == "offline-password"
    assert not lazy

def get_trading_dates(start, end, market="cn"):
    return list(pd.bdate_range(start,end).date)

def all_instruments(type, market):
    return pd.DataFrame({"order_book_id":["510300.XSHG"],"symbol":["510300"],
                         "listed_date":["2012-05-28"],"de_listed_date":[None]})

def get_price(ids, start_date, end_date, fields=None, **options):
    dates = pd.bdate_range(start_date,end_date)
    frame = pd.DataFrame({"order_book_id":ids[0], "date":dates,
                          "open":4., "high":4.5, "low":3.9,
                          "close":[4.+d.day/100 for d in dates],
                          "volume":100000., "total_turnover":410000.})
    return frame.set_index(["order_book_id","date"])[fields or ["open","high","low","close","volume","total_turnover"]]
"""


def test_reconcile_real_pipeline_with_fixture_vendor(tmp_path, monkeypatch):
    import importlib.util

    provider = tmp_path / "vendor"
    provider.mkdir()
    module_path = provider / "rqdatac.py"
    module_path.write_text(FAKE_VENDOR, encoding="utf8")
    monkeypatch.syspath_prepend(str(provider))
    monkeypatch.setenv("RQ_USER", "offline-user")
    monkeypatch.setenv("RQ_PASSWORD", "offline-password")
    monkeypatch.setenv("RQ_HOST", "offline.invalid:1")
    spec = importlib.util.spec_from_file_location("reference_fixture", module_path)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    report = {}
    execute(fixture, tmp_path / "runtime", "510300.SH", date(2025, 1, 2), date(2025, 1, 3), report)
    assert report["restart_verified"]
    assert [row["rq_raw_close"] for row in report["prices"]] == [4.02, 4.03]
    assert report["rows"] == {"rq.instruments": 2, "rq.bars": 2, "rq.paused": 2}
    assert len(set(job["job_id"] for job in report["jobs"])) == 2


@pytest.mark.parametrize("closes", [[4.0, 4.0], [float("nan")], [float("inf")], [-1.0]])
def test_reference_requires_unique_valid_quotes(closes):
    class Vendor:
        def get_price(self, *args, **kwargs):
            return pd.DataFrame(
                {
                    "order_book_id": ["510300.XSHG"] * len(closes),
                    "date": ["2025-01-02"] * len(closes),
                    "close": closes,
                }
            )

    day = date(2025, 1, 2)
    with pytest.raises(ValueError, match="参考行情"):
        expected_prices(Vendor(), "510300.XSHG", day, day, [day])
