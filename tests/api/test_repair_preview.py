"""A desktop confirmation is tied to a particular live plan."""

import pandas as pd
from fastapi.testclient import TestClient

from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.session_coverage import market_sessions
from apps.api.main import app
from apps.api.services import data_sync_service


def test_preview_counts_sessions_and_rejects_stale_confirmation(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path)
    monkeypatch.setattr(data_sync_service, "RuntimeStore", lambda: store)
    client = TestClient(app)
    dates, _ = market_sessions(pd.Timestamp("2024-01-02"), pd.Timestamp("2024-12-31"))
    dates = dates[:205]
    codes = ["600000.SH", "600001.SH"]
    keys = pd.MultiIndex.from_product([codes, dates], names=["symbol", "date"]).to_frame(index=False)
    store.write("rq.paused", keys.assign(paused=False))
    bars = keys.assign(open=10., high=11., low=9., close=10., raw_close=10., volume=10., amount=100.)
    store.write("rq.bars", bars[bars.date.isin(dates[::2])])
    response = client.post("/api/data-sync/readiness", json={
        "symbols": codes, "start": str(dates[0].date()), "end": str(dates[-1].date()),
        "project_id": "preview"
    })
    report = response.json()
    preview = report["repair_preview"]
    assert preview["steps"] == 102 and preview["targets"] == 204
    assert [b["targets"] for b in preview["batches"]] == [200, 4]
    assert preview["batches"][1]["start"] == str(dates[201].date())
    assert preview["batches"][1]["end"] == str(dates[203].date())
    store.write("rq.bars", bars[bars.date.eq(dates[201])])
    url = f"/api/data-sync/readiness/{report['report_id']}/repair"
    params = {"confirm_repair": True, "batch_index": 1, "plan_digest": preview["digest"]}
    assert client.post(url, params=params).status_code == 409
    assert not store.operations.list_repairs()
