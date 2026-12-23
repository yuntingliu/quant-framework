import { useState } from "react"
import { CumulativeReturnsChart } from "@/components/charts"
import type { BacktestComparison } from "@/lib/api"

const metrics = [
  ["total_return", "累计收益", "Total return", true],
  ["annual_return", "年化收益", "Annual return", true],
  ["annual_vol", "年化波动率", "Annual volatility", true],
  ["sharpe", "夏普比率", "Sharpe", false],
  ["max_drawdown", "最大回撤", "Max drawdown", true],
  ["calmar", "卡玛比率", "Calmar", false],
] as const

const reasons: Record<string, [string,string]> = {
  project_id: ["项目", "project"], project_strategy_id: ["策略", "strategy"],
  start_date: ["开始日期", "start date"], end_date: ["结束日期", "end date"],
  dates: ["交易日", "trading dates"], profile: ["数据模式", "profile"],
  validation_source_sha256: ["验证代码", "validation code"], data_snapshot: ["数据快照", "snapshot"],
  settings: ["项目设置", "settings"], execution: ["成本或执行规则", "costs or execution"],
}

export function VersionPerformance({ data, zh }: { data: BacktestComparison; zh: boolean }) {
  const [reverse, setReverse] = useState(false)
  const [dd, setDD] = useState(false)
  const pair = data.version_pair
  if (!pair) return null
  if (!pair.runs.length) return <p role="alert">{zh ? "收益序列为空、缺失或日期重复，无法计算版本差值。" : "Missing or invalid returns or duplicate dates. No deltas available."}</p>
  const runs = reverse ? [...pair.runs].reverse() : pair.runs
  const labels = runs.map(run => {
    const row = data.metrics.find(item => item.id === run.id)
    return [row?.strategy_name, run.revision != null ? "v" + run.revision : "", run.id].filter(Boolean).join(" · ")
  })
  const indices = [0, 0]
  const points = data.dates.map((date, index) => {
    const point: Record<string, string | number> = { date }
    runs.forEach((run, i) => {
      const nav = data.series[run.id][index]
      if (nav != null) point["run" + i] = dd ? run.drawdown[indices[i]++] : nav
    })
    return point
  })
  function format(value: number | null | undefined, percent: boolean, delta = false) {
    if (value == null || !Number.isFinite(value)) return "—"
    const n = (value * (percent ? 100 : 1)).toFixed(2)
    return (delta && Number(n) > 0 ? "+" : "") + n + (percent ? (delta ? (zh ? " 个百分点" : " pp") : "%") : "")
  }
  return <section className="version-performance">
    <div className="flex flex-wrap items-center gap-3">
      <strong>{zh ? "版本绩效" : "Version performance"}</strong>
      <button type="button" className="report-evidence-open" onClick={() => setReverse(!reverse)}>{zh ? "交换基准和目标" : "Swap baseline and target"}</button>
      <button type="button" className="report-evidence-open" onClick={() => setDD(!dd)}>{dd ? (zh ? "查看净值" : "Show NAV") : (zh ? "查看回撤" : "Show drawdown")}</button>
    </div>
    {pair.issues.length > 0 && <p className="workbench-message warning">
      {zh ? "以下条件不同或缺失，已隐藏差值：" : "Deltas hidden. Different or missing: "}
      {pair.issues.map(key => reasons[key]?.[zh ? 0 : 1] ?? key).join(zh ? "、" : ", ")}
    </p>}
    <div className="analytics-table-wrap">
      <table className="analytics-table compact">
        <thead><tr><th>{zh ? "指标" : "Metric"}</th>
          {labels.map((label, i) => <th key={label}>{(zh ? ["基准", "目标"] : ["Baseline", "Target"])[i]} · {label}<br />{data.metrics.find(m => m.id === runs[i].id)?.start_date} – {data.metrics.find(m => m.id === runs[i].id)?.end_date}</th>)}
          <th>{zh ? "目标 − 基准" : "Target − baseline"}</th></tr></thead>
        <tbody>{metrics.map(([key, cn, en, pct]) => {
          const delta = pair.delta[key]
          return <tr key={key}><th scope="row">{zh ? cn : en}</th>
            {runs.map(run => <td key={run.id}>{format(run.values[key], pct)}</td>)}
            <td><strong>{format(delta == null ? null : reverse ? -delta : delta, pct, true)}</strong></td></tr>
        })}</tbody>
      </table>
    </div>
    <p className="text-xs text-muted-foreground">{zh ? "回撤从初始净值 1 起算。卡玛比率 = 年化收益 ÷ 最大回撤绝对值。— 表示不可计算或条件不匹配。" : "Drawdown starts at NAV 1. Calmar = annual return / absolute max drawdown. — indicates unavailable or unmatched values."}</p>
    <strong>{dd ? (zh ? "回撤" : "Drawdown") : (zh ? "累计净值" : "NAV")}</strong>
    <CumulativeReturnsChart data={points} series={labels.map((name,i) => ({key: "run" + i, name}))} height={245} yAxisFormat={dd ? "percent" : "decimal"} />
  </section>
}
