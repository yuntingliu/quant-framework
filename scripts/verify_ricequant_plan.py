"""Run issue #13 against real RQData in an isolated, timestamped runtime."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import socket
import sys
from datetime import date, datetime, time, timezone
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from alphalab.dataio.provider_retry import provider_call, redact_credentials
from alphalab.dataio.providers.rq import RQDataClient
from alphalab.dataio.recipes import render_builtin_recipe
from alphalab.dataio.runtime import RuntimeStore
from alphalab.dataio.symbols import canonical_a_share_symbol, to_rq_symbol
from alphalab.dataio.sync import SyncJobManager
from alphalab.dataio.sync_plans import TradingSchedule

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "issue13-ricequant"
TEMPLATE = "rq.etf_daily"


def configure():
    os.environ.setdefault("RQ_HOST", "222.29.71.3:16010")
    os.environ.setdefault("RQ_USER", "pkulab")
    host, port = os.environ["RQ_HOST"].rsplit(":", 1)
    try:
        with socket.create_connection((host, int(port)), timeout=8):
            pass
    except OSError as exc:
        raise RuntimeError("无法连接米筐端口。请连接北大校园网或校方 VPN 后重试。") from exc
    if not os.environ.get("RQ_PASSWORD"):
        if not sys.stdin.isatty():
            raise RuntimeError("非交互运行需要设置 RQ_PASSWORD 环境变量。")
        password = input("请输入课程提供的米筐密码（输入时可见），然后按回车：")
        if not password:
            raise ValueError("米筐密码为空。")
        os.environ["RQ_PASSWORD"] = password


def expected_prices(rq, symbol, start, end, sessions):
    raw = provider_call(
        lambda: rq.get_price(
            [symbol],
            start_date=start,
            end_date=end,
            frequency="1d",
            fields=["close"],
            adjust_type="none",
            skip_suspended=False,
            expect_df=True,
            market="cn",
        )
    )
    frame = pd.DataFrame(raw).reset_index()
    if "order_book_id" not in frame or set(frame["order_book_id"]) != {symbol}:
        raise ValueError("米筐参考行情没有返回指定的 ETF。")
    dates = pd.to_datetime(frame["date"] if "date" in frame else frame["datetime"]).dt.date
    values = pd.Series(pd.to_numeric(frame["close"]).to_numpy(), index=dates)
    if (
        values.index.has_duplicates
        or set(values.index) != set(sessions)
        or not values.map(lambda v: math.isfinite(v) and v > 0).all()
    ):
        raise ValueError("参考行情日期、收盘价或唯一性检查失败。请选择已上市且有行情的 ETF。")
    return values.sort_index()


def partition_hashes(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*.parquet"))
    }


def execute(rq, runtime, symbol, start, end, report):
    vendor_symbol = to_rq_symbol(symbol)
    symbol = canonical_a_share_symbol(vendor_symbol)
    sessions = sorted(
        {
            pd.Timestamp(day).date()
            for day in provider_call(lambda: rq.get_trading_dates(start, end, market="cn"))
        }
    )
    if not sessions or sessions[0] < start or sessions[-1] > end:
        raise ValueError("指定范围内没有有效交易日，或日历与范围不符。")
    report["trading_sessions"] = [str(day) for day in sessions]
    reference = expected_prices(rq, vendor_symbol, start, end, sessions)
    report["stage"] = "scheduled_acquisition"
    manager = SyncJobManager(runtime)
    try:
        source = render_builtin_recipe(TEMPLATE, start=str(start), end=str(end), symbols=[symbol])
        draft = manager.operations.save_recipe_draft(PROJECT, source, selected_template_id=TEMPLATE)
        plan = manager.plans.save(
            PROJECT, source, draft["source_sha256"], TradingSchedule(sessions=sessions)
        )
        report.update(plan_id=plan, recipe_sha256=draft["source_sha256"], jobs=[])

        def window(day):
            return datetime.combine(day, time(16), ZoneInfo("Asia/Shanghai"))

        manager.plans.tick(manager, window(sessions[0]))
        if manager.operations.list_jobs():
            raise RuntimeError("暂停的计划意外创建了任务。")
        manager.plans.enable(plan, True)
        for day in sessions:
            report["current_session"] = str(day)
            # Inject only the scheduler clock. All vendor reads are for historical data.
            manager.plans.tick(manager, window(day))
            manager.plans.tick(manager, window(day))
            manager.shutdown()
            entry = manager.plans.list(PROJECT)[0]["history"][0]
            report["jobs"].append(entry)
            if entry["session"] != str(day) or entry["status"] != "succeeded":
                raise RuntimeError(f"{day} 计划执行失败。{entry.get('failure', entry['status'])}")
            print(f"{day} 任务成功  {entry['job_id']}", flush=True)
            if day != sessions[-1]:
                manager = SyncJobManager(runtime)
        before = partition_hashes(runtime)
        before_history = manager.plans.list(PROJECT)[0]["history"]
        report["stage"] = "restart_verification"
        manager = SyncJobManager(runtime)
        manager.plans.tick(manager, window(sessions[-1]))
        manager.shutdown()
        after_history = manager.plans.list(PROJECT)[0]["history"]
        if (
            not before
            or before != partition_hashes(runtime)
            or before_history != after_history
            or len(manager.operations.list_jobs(limit=len(sessions) + 1)) != len(sessions)
        ):
            raise RuntimeError("重启复查发现重复任务、历史变化或分区变化。")
        report.update(restart_verified=True, partitions=before)
    finally:
        manager.shutdown()
    report["stage"] = "price_reconciliation"
    store = RuntimeStore(runtime)
    bars = store.read("rq.bars")
    bars = bars.loc[bars["symbol"].eq(symbol)].copy()
    actual = bars.set_index(pd.to_datetime(bars["date"]).dt.date)["raw_close"].sort_index()
    pd.testing.assert_series_equal(
        actual,
        reference,
        check_names=False,
        check_dtype=False,
        check_exact=False,
        rtol=1e-10,
        atol=1e-10,
    )
    report["prices"] = [
        {
            "session": str(day),
            "symbol": symbol,
            "rq_raw_close": float(reference[day]),
            "partition_raw_close": float(actual[day]),
        }
        for day in sessions
    ]
    report["rows"] = {
        name: len(store.read(name)) for name in ("rq.instruments", "rq.bars", "rq.paused")
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="510300.SH", help="Shanghai or Shenzhen ETF")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2025, 1, 2))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 1, 3))
    args = parser.parse_args()
    if args.start > args.end or args.end >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
        parser.error("请选择已经结束的历史日期，并保证开始日期不晚于结束日期。")
    out = (
        ROOT
        / "build"
        / "issue13-live"
        / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:6])
    )
    out.mkdir(parents=True)
    report = {
        "status": "failed",
        "stage": "campus_connection",
        "symbol": args.symbol,
        "start": str(args.start),
        "end": str(args.end),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    print(f"本次验收目录：{out}", flush=True)
    try:
        report["rqdatac_version"] = version("rqdatac")
        configure()
        report["stage"] = "provider_login"
        rq = RQDataClient.from_env().connect()
        report["stage"] = "provider_calendar_and_reference"
        execute(rq, out / "runtime", args.symbol, args.start, args.end, report)
        report.update(status="passed", stage="complete")
    except Exception as exc:
        report["error"] = redact_credentials(str(exc))[:1000]
        print(report["error"], file=sys.stderr)
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        (out / "result.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
        )
        print(f"验收状态：{report['status']}  记录：{out / 'result.json'}", flush=True)
    return int(report["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
