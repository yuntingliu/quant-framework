"""Verify the built comparison UI against the independent saved return series."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path

from scripts.demo_issue17_publication import workstation


def verify(folder: Path, chromium: str | None = None):
    from playwright.sync_api import expect, sync_playwright

    case = json.loads((folder / "case.json").read_text(encoding="utf8"))
    before, changed, restored = case["runs"]
    live = case["changed_live_control"]
    assert before["returns"] == restored["returns"] != changed["returns"]
    os.environ.update(
        ALPHALAB_RUNTIME_DIR=str(folder / "runtime"),
        ALPHALAB_APP_DATA_DIR=str(folder / "seed"),
        ALPHALAB_AGENT_MODE="local",
        CONEXUS_MODEL_API_KEY="",
        CONEXUS_MODEL_BASE_URL="",
    )
    with (
        workstation(Path(__file__).resolve().parents[1], folder) as client,
        sync_playwright() as pw,
    ):

        def jobs():
            result = client.get("/api/backtests/jobs?limit=100")
            result.raise_for_status()
            return {job["id"] for job in result.json()}

        def total(record):
            return math.prod(1 + r["value"] for r in record["returns"]) - 1

        original_jobs = jobs()
        browser = pw.chromium.launch(executable_path=chromium)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.add_init_script(
                'localStorage.setItem("alphalab-language","zh");'
                'localStorage.setItem("alphalab-language-default-version","3")'
            )
            page.goto(str(client.base_url) + "/app/")
            page.get_by_role("button", name="Momentum comparison").first.click()
            page.get_by_title("因子检验、策略回测、归因与报告证据", exact=True).click()
            page.get_by_role("tab", name="策略对比").click()
            picker = page.locator(".backtest-comparison-picker")
            panel = page.locator(".version-performance")
            delta = panel.locator("tbody tr").first.locator("td").last

            def choose(other):
                picker.locator("label").filter(has_text=before["id"]).wait_for()
                checked = picker.locator("input:checked")
                while checked.count():
                    checked.first.uncheck()
                for run in (before, other):
                    picker.locator("label").filter(has_text=run["id"]).locator("input").check()
                for run in (before, other):
                    expect(panel.locator("thead")).to_contain_text(run["id"])

            choose(changed)
            difference = (total(changed) - total(before)) * 100
            expect(delta).to_have_text(f"{difference:+.2f} 个百分点")
            panel.get_by_role("button", name="交换基准和目标").click()
            expect(delta).to_have_text(f"{-difference:+.2f} 个百分点")
            panel.get_by_role("button", name="查看回撤").click()
            expect(panel.get_by_role("button", name="查看净值")).to_be_visible()
            expect(panel.locator("path.recharts-line-curve")).to_have_count(2)
            choose(restored)
            expect(delta).to_have_text("0.00 个百分点")
            choose(live)
            expect(panel.get_by_text("数据快照", exact=False)).to_be_visible()
            expect(delta).to_have_text("—")
            assert not errors, errors
            assert jobs() == original_jobs
            print(
                "PASS: signed delta, reversal, drawdown, restoration, different snapshot, no new jobs"
            )
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="Disposable output of scripts.demo_issue17_finance"
    )
    parser.add_argument("--chromium", help="Optional path to Chromium or Edge")
    args = parser.parse_args()
    verify(args.directory.resolve(), args.chromium)
