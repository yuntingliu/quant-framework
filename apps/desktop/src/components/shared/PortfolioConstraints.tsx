import { Badge } from "@/components/ui/badge"
import type {
  ConstraintCheckRecord,
  ConstraintCheckRow,
  ConstraintEventRow,
  ConstraintEvidence,
  ConstraintFailure,
  PortfolioConstraintRunSummary,
} from "@/lib/api"
import { FAILURE_LABELS } from "@/lib/portfolioConstraints"

const STAGE_LABELS: Record<string, string> = {
  optimizer: "优化器",
  target: "目标权重复核",
  planned: "执行计划复核",
}

const STATUS_LABELS: Record<ConstraintCheckRow["status"], string> = {
  pass: "通过",
  fail: "违反",
  improved: "改善中",
  not_evaluated: "无法计算",
}

const BOUND_LABELS: Record<string, string> = {
  upper: "上限",
  lower: "下限",
  max_abs_deviation: "最大偏离",
  max_weight: "单票上限",
  max_turnover: "换手上限",
  target_gross: "目标仓位",
}

function pct(value: number | null | undefined, digits = 2) {
  return typeof value === "number" && Number.isFinite(value) ? `${(value * 100).toFixed(digits)}%` : "—"
}

function limitText(check: ConstraintCheckRow) {
  if (check.kind === "benchmark_deviation" && check.upper !== null && check.lower !== null) return `±${pct(check.upper)}`
  return [check.lower !== null ? `≥ ${pct(check.lower)}` : "", check.upper !== null ? `≤ ${pct(check.upper)}` : ""].filter(Boolean).join("，") || "—"
}

function statusBadge(status: ConstraintCheckRow["status"]) {
  const variant = status === "pass" ? "secondary" : status === "improved" ? "outline" : "destructive"
  return <Badge variant={variant}>{STATUS_LABELS[status] ?? status}</Badge>
}

/** Checks for one decision; failures first, then the tightest passing checks. */
export function ConstraintChecksTable({ record, limit = 30 }: { record: ConstraintCheckRecord; limit?: number }) {
  const order = { fail: 0, not_evaluated: 1, improved: 2, pass: 3 } as const
  const rows = [...record.checks].sort((left, right) =>
    order[left.status] - order[right.status] || (left.slack ?? 0) - (right.slack ?? 0))
  return <div className="analytics-table-wrap">
    <table className="analytics-table compact">
      <thead><tr><th>层级</th><th>规则</th><th>对象</th><th>实际值</th><th>限制</th><th>距边界</th><th>状态</th></tr></thead>
      <tbody>{rows.slice(0, limit).map((check) => <tr key={`${check.layer}/${check.constraint_id}/${check.subject}/${check.stage}`}>
        <td>{check.layer === "project" ? "项目" : "策略"}</td>
        <td><code>{check.constraint_id}</code></td>
        <td><code>{check.subject}</code></td>
        <td>{pct(check.actual)}{typeof check.reference === "number" ? `（下单前 ${pct(check.reference)}）` : ""}</td>
        <td>{limitText(check)}</td>
        <td>{pct(check.slack)}</td>
        <td>{statusBadge(check.status)}{check.reason_code ? <small> {check.reason_code}</small> : null}</td>
      </tr>)}</tbody>
    </table>
    {record.truncated || rows.length > limit ? <p className="text-xs text-muted-foreground">另有 {record.omitted_passing_checks + Math.max(0, rows.length - limit)} 条通过的检查未显示。</p> : null}
  </div>
}

/** The core's evidence for one target or planned check. */
export function ConstraintEvidencePanel({ evidence }: { evidence: ConstraintEvidence }) {
  const unclassified = Object.entries(evidence.unclassified_symbols ?? {})
  return <section className="strategy-preview-constraints">
    <header>
      <strong>组合约束 · {STAGE_LABELS[evidence.stage] ?? evidence.stage}</strong>
      <span>{evidence.as_of}{evidence.data_version ? ` · 资料 ${evidence.data_version.slice(0, 12)}` : ""}</span>
    </header>
    {evidence.plan_blocked ? <div className="workbench-message warning">该执行计划会加重或新增违规，未入账；持仓保持下单前状态。</div> : null}
    {evidence.checks ? <ConstraintChecksTable record={evidence.checks} /> : null}
    {evidence.binding?.length ? <p className="text-xs text-muted-foreground">卡在边界的规则：{evidence.binding.map((item) => `${item.constraint_id}/${item.subject}`).join("、")}</p> : null}
    {unclassified.length ? <p className="text-xs text-muted-foreground">归入未分类组：{unclassified.map(([classification, symbols]) => `${classification}：${symbols.join("、")}`).join("；")}</p> : null}
  </section>
}

/** Why a decision or a run failed, with the user's adjustment options. */
export function ConstraintFailurePanel({ failure }: { failure: ConstraintFailure }) {
  const options = new Map<number, NonNullable<ConstraintFailure["suggestions"]>>()
  for (const item of failure.suggestions ?? []) options.set(item.option, [...(options.get(item.option) ?? []), item])
  const sufficient = (failure.suggestions ?? []).every((item) => item.sufficient !== false)
  return <section className="strategy-preview-constraints constraint-failure">
    <header>
      <strong>{FAILURE_LABELS[failure.code] ?? failure.code}</strong>
      <span>{[failure.stage ? STAGE_LABELS[failure.stage] ?? failure.stage : "", failure.as_of ?? ""].filter(Boolean).join(" · ")}</span>
    </header>
    {failure.message ? <p className="text-xs text-muted-foreground">{failure.message}</p> : null}
    {failure.conflicting_constraints?.length ? <p>冲突的规则：{failure.conflicting_constraints.map((id) => <code key={id}>{id} </code>)}</p> : null}
    {options.size ? <div>
      <strong>{sufficient
        ? "可选调整（任选其一即可，系统不会自动修改规则）"
        : "可选调整（风险预算没有一起检查，调整后仍可能不可行；系统不会自动修改规则）"}</strong>
      <ol>{[...options.entries()].map(([option, items]) => <li key={option}>{items.map((item) =>
        `${item.constraint_id}${item.subject ? `/${item.subject}` : ""} ${BOUND_LABELS[item.bound] ?? item.bound} ${pct(item.current)} → ${pct(item.suggested)}`).join("；")}</li>)}</ol>
    </div> : null}
    {failure.solver ? <p className="text-xs text-muted-foreground">求解器：{String(failure.solver.message ?? "")}（状态 {String(failure.solver.status ?? "—")}，迭代 {String(failure.solver.iterations ?? "—")}）</p> : null}
    {failure.checks?.checks?.length ? <ConstraintChecksTable record={failure.checks} /> : null}
  </section>
}

function Metric({ label, value }: { label: string; value: string }) {
  return <div className="analytics-kpi"><span>{label}</span><strong>{value}</strong></div>
}

/** Run-level constraint record for the validation workbench. */
export function ConstraintRunPanel({ summary, rows }: { summary: PortfolioConstraintRunSummary; rows: ConstraintEventRow[] }) {
  const failedTargets = summary.target.checks.fail ?? 0
  // Rows arrive newest first across both stages (events?kind=constraints&order=desc).
  const recent = rows
    .filter((row) => row.portfolio_constraints?.stage === "target" || row.kind === "planned_constraint_check")
    .slice(0, 12)
  const binding = Object.entries(summary.binding)
  return <div>
    <div className="analytics-kpi-grid workbench-kpis">
      <Metric label="复核的调仓决策" value={String(summary.target.decisions)} />
      <Metric label="目标违规检查" value={String(failedTargets)} />
      <Metric label="被拦下的执行计划" value={`${summary.planned.blocked}/${summary.planned.plans}`} />
      <Metric label="改善中的执行计划" value={String(summary.planned.improved)} />
      <Metric label="核对的数据版本" value={String(summary.data_versions)} />
      <Metric label="协方差修复" value={String(summary.covariance_repairs)} />
    </div>
    {summary.data_version_mismatches.length ? <div className="workbench-message error">引擎重建的约束资料与策略进程不一致（{summary.data_version_mismatches.length} 个日期），请检查数据。</div> : null}
    {summary.blocked_plans.length ? <div className="workbench-message warning">被拦下的计划：{summary.blocked_plans.map((item) => `${item.date}（${item.failing.join("、") || "违规加重"}）`).join("；")}</div> : null}
    {binding.length ? <p className="text-xs text-muted-foreground">经常卡在边界的规则：{binding.map(([key, count]) => `${key} ×${count}`).join("、")}</p> : null}
    {recent.map((row, index) => row.portfolio_constraints
      ? <ConstraintEvidencePanel key={`${row.date}-${index}`} evidence={row.portfolio_constraints} />
      : null)}
    <p className="text-xs text-muted-foreground">规则指纹：项目 {summary.project_constraint_set_sha256?.slice(0, 12) ?? "—"}；策略 {summary.strategy_constraint_set_sha256.map((value) => value.slice(0, 12)).join("、") || "—"}</p>
  </div>
}
