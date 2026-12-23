"""Exercise the built workbench against a disposable demo_issue17_publication --experiment case."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from scripts.demo_issue17_publication import wait_for, workstation


def verify(folder, chromium=None):
    case = json.loads((folder / "case.json").read_text())
    evidence = json.loads((folder / "experiment-evidence.json").read_text())
    project = evidence["project"]
    artifacts = folder / "browser"
    artifacts.mkdir(exist_ok=True)
    os.environ.update(ALPHALAB_AGENT_MODE="local", ALPHALAB_RUNTIME_DIR=str(folder / "runtime"),
                      ALPHALAB_APP_DATA_DIR=str(folder / "seed"))
    with workstation(Path(__file__).resolve().parents[1], folder) as client, sync_playwright() as engine:
        def get(path):
            response = client.get("/api" + path)
            response.raise_for_status()
            return response.json()

        def jobs():
            return {job["id"] for job in get("/backtests/jobs?limit=100")}

        validation_path = f"/validation/projects/{project}"
        valid = get(validation_path)
        package = get("/backtests/" + case["runs"][0]["id"])["provenance"]["validation_source_package"]
        target = package["revision"]
        original = valid["source"].replace("periods_per_year: int = 250", "periods_per_year: int = 252")
        assert hashlib.sha256(original.encode()).hexdigest() == package["source_sha256"]
        modified = original.replace("periods_per_year: int = 252", "periods_per_year: int = 250")
        assert original != modified
        client.put("/api" + validation_path, json={"source": modified, "expected_source_sha256": valid["source_sha256"],
                                                   "confirm_write": True}).raise_for_status()
        before = jobs()
        browser = engine.chromium.launch(executable_path=chromium)
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        page.set_default_timeout(20000)
        page.add_init_script('localStorage.setItem("alphalab-language","zh");'
                             'localStorage.setItem("alphalab-language-default-version","3")')
        url = str(client.base_url) + "/app/"
        validation = page.get_by_title("因子检验、策略回测、归因与报告证据", exact=True)
        try:
            page.goto(url)
            page.get_by_role("button", name=re.compile("Momentum comparison")).first.click()
            validation.click()
            annual = page.get_by_role("spinbutton", name="年化周期", exact=True).first
            expect(annual).to_have_value("250")
            page.get_by_role("button", name="恢复验证版本", exact=True).click()
            page.get_by_label("历史修订", exact=True).select_option(str(target))
            page.get_by_role("button", name="确认校验并恢复").click()
            with page.expect_response(lambda r: r.url.endswith("/restore") and r.request.method == "POST") as restored:
                page.get_by_role("button", name="创建恢复修订").click()
            receipt = restored.value.json()
            expect(page.get_by_text(f"已恢复为新修订 r{receipt['revision']}", exact=False)).to_be_visible()
            page.screenshot(path=artifacts / "validation-restore.png")
            page.get_by_role("button", name="工作台", exact=True).click()
            expect(annual).to_have_value("252")
            page.reload()
            validation.click()
            expect(annual).to_have_value("252")
            assert get(validation_path)["source"] == original and jobs() == before

            source = case["runs"][0]["id"]
            history = page.get_by_label("选择历史回测", exact=True)
            history.select_option(source)
            page.get_by_role("button", name="复现此回测").click()
            with page.expect_response(lambda r: r.url.endswith(f"/{source}/replay")) as submitted:
                page.get_by_role("button", name="确认复现").click()
            assert submitted.value.ok, submitted.value.text()
            job = submitted.value.json()["id"]
            replay = wait_for(client, "/api/backtests/jobs/" + job,
                              lambda v: v["status"] not in {"queued", "running"})
            assert replay["status"] == "succeeded", replay
            result_id = replay["result_id"]
            expect(history).to_have_value(result_id, timeout=30000)
            expect(page.get_by_text("复现来源", exact=False).filter(has_text=source)).to_be_visible()
            actual = get("/backtests/" + result_id)
            saved = get("/backtests/" + source)
            assert actual["id"] != saved["id"]
            assert actual["provenance"]["replay_of"] == source
            assert actual["provenance"]["data_manifest_id"] == case["manifest"]
            for field in ("strategy_revision", "validation_revision", "strategy_source_sha256",
                          "validation_source_sha256", "settings", "start_date", "end_date"):
                assert actual[field] == saved[field], field
            assert actual["provenance"]["recipe_version"] == saved["provenance"]["recipe_version"]
            assert actual["returns"] == saved["returns"] and actual["total_return"] == saved["total_return"]
            page.screenshot(path=artifacts / "backtest-replay.png")
            after = jobs()
            assert after - before == {job}

            # Start each drill-down on another project to exercise the real project switch.
            reader_project = "evidence-reader"
            if reader_project not in {item["id"] for item in get("/strategy/projects")}:
                client.post("/api/strategy/projects", json={
                    "project_id": reader_project, "name": "Report reader", "confirm_save": True,
                    "confirm_python_execution": True,
                }).raise_for_status()
            for kind, count in (("experiment", 3), ("trial", 1)):
                page.goto(url)
                page.get_by_role("button", name=re.compile("Report reader")).first.click()
                page.wait_for_function("localStorage.getItem('alphalab-selected-project') === 'evidence-reader'")
                page.get_by_title("Agent 文档、表格、图表与导出", exact=True).click()
                page.get_by_role("button", name=re.compile("Momentum experiment · held-out trial")).first.click()
                page.get_by_role("button", name="证据", exact=True).click()
                row = page.locator(".report-evidence-list > article").filter(has_text=f"{kind} · {evidence[kind]}")
                row.get_by_role("button", name="查看结果").click()
                detail = page.get_by_role("region", name="实验结果")
                expect(detail.locator("tbody tr")).to_have_count(count)
                assert page.evaluate('localStorage.getItem("alphalab-selected-project")') == project
                trial = detail.get_by_role("row").filter(has_text=evidence["trial"])
                expect(trial).to_contain_text("测试")
                expect(trial).to_contain_text(f"{evidence['total_return']:.2%}")
                detail.scroll_into_view_if_needed()
                page.screenshot(path=artifacts / f"report-{kind}.png")
                trial.get_by_role("button", name=evidence["backtest"], exact=True).click()
                expect(history).to_have_value(evidence["backtest"], timeout=20000)
                expect(page.get_by_text("数据快照", exact=False).filter(has_text=case["manifest"]).first).to_be_visible()
                if kind == "trial":
                    history.scroll_into_view_if_needed()
                    page.screenshot(path=artifacts / "held-out-backtest.png")
                assert jobs() == after
            summary = {"project": project, "restored_revision": receipt["revision"],
                       "restored_from": target, "original": source, "replay": result_id,
                       "equal_daily_returns": len(actual["returns"]), "replay_total_return": actual["total_return"],
                       "manifest": case["manifest"],
                       "report": evidence["report"], "experiment": evidence["experiment"], "trial": evidence["trial"],
                       "held_out_backtest": evidence["backtest"], "held_out_return": evidence["total_return"],
                       "jobs_created_by_replay": 1, "jobs_created_by_navigation": 0}
            (artifacts / "results.json").write_text(json.dumps(summary, indent=2))
            print(json.dumps(summary, indent=2))
        except Exception:
            print(page.locator("body").inner_text()[:4300], flush=True)
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Disposable publication demo directory")
    parser.add_argument("--chromium", help="Optional installed Chromium or Edge executable")
    args = parser.parse_args()
    verify(args.directory.resolve(), args.chromium)
