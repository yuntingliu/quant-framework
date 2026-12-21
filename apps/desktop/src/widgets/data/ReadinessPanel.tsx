import { useEffect, useMemo, useRef, useState } from "react"
import { ClipboardCheck, Loader2, Wrench } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { useConfirm } from "@/hooks/useConfirm"
import { api } from "@/lib/api"

import { repairError, repairUrl, selection, type RepairPreview } from "./repairPreview"

interface Finding {
  rule: string
  level: "blocked" | "warning" | "not_evaluated"
  message: string
  evidence?: Record<string, unknown>
  remedy?: Record<string, unknown> | null
}

interface ReadinessReport {
  report_id: string
  repair_preview?: RepairPreview
  data_version: { session_coverage?: { missing_keys?: number; unknown_keys?: number } }
  status: "ready" | "warning" | "partial" | "blocked"
  complete: boolean
  counts: { blocked: number; warning: number; not_evaluated: number }
  scope: { symbols: string[]; start: string; end: string; as_of: string }
  rule_version: string
  checked_at: string
  findings: Finding[]
  evaluated_rules: string[]
  unevaluated_rules: Array<{ rule: string; reason: string }>
}

interface RepairStep {
  step_id: string
  status: string
  resolved: boolean
  message: string
}

interface RepairRun {
  id: string
  status: string
  result?: { status: string; steps?: RepairStep[]; message: string } | null
}

interface Props {
  projectId: string
  start: string
  end: string
  symbols: string[]
  requirements: Record<string, unknown>
}

const FALLBACK_FIELDS: Record<string, string[]> = {
  "rq.daily_factors": ["market_cap"],
  "canonical.fundamentals": ["roe"],
}

function asStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.map(String).filter(Boolean) : []
}

function scopeFields(requirements: Record<string, unknown>): Record<string, string[]> {
  const fields: Record<string, string[]> = {}
  const pairs: Array<[string, string]> = [
    ["daily_factors", "rq.daily_factors"],
    ["fundamentals", "canonical.fundamentals"],
    ["bars", "rq.bars"],
  ]
  for (const [key, dataset] of pairs) {
    const values = asStrings(requirements[key])
    if (values.length) fields[dataset] = values
  }
  return Object.keys(fields).length ? fields : FALLBACK_FIELDS
}

function levelClass(level: Finding["level"]): string {
  if (level === "blocked") return "border-red-300 text-red-600"
  if (level === "warning") return "border-amber-300 text-amber-600"
  return "border-slate-300 text-slate-500"
}

export function ReadinessPanel(props: Props) {
  // Changing a contract discards the previous confirmation and its polling loop.
  return <ScopedReadiness key={JSON.stringify(props)} {...props} />
}

function ScopedReadiness({ projectId, start, end, symbols, requirements }: Props) {
  const confirm = useConfirm()
  const [report, setReport] = useState<ReadinessReport | null>(null)
  const [repair, setRepair] = useState<RepairRun | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const fields = useMemo(() => scopeFields(requirements), [requirements])
  const indexes = useMemo(() => asStrings(requirements.index_components), [requirements])
  const timer = useRef<number | null>(null)
  const mounted = useRef(true)
  const [index, setIndex] = useState<number | null>(null)
  const plan = report?.repair_preview
  const current = selection(plan, index)
  const sessions = report?.data_version.session_coverage
  const running = repair?.status === "running" || repair?.status === "queued"
  const scope = current && [
    index === null ? "本次" : `第 ${index + 1} 批`, current.datasets.join("、"),
    `${current.start} 至 ${current.end}`, `${current.symbols} 只证券`,
    `${current.targets} 个行情目标`, `${current.steps} 步`,
  ].join(" · ")

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      if (timer.current !== null) window.clearTimeout(timer.current)
    }
  }, [])

  async function check(keepRepair = false) {
    if (!symbols.length) return
    setBusy(true)
    setError("")
    setIndex(null)
    setReport(null)
    if (!keepRepair) setRepair(null)
    try {
      const result = await api.post<ReadinessReport>("/data-sync/readiness", {
        project_id: projectId,
        symbols,
        start,
        end,
        as_of: end,
        fields,
        indexes,
      })
      setReport(result)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    } finally {
      setBusy(false)
    }
  }

  function watchRepair(id: string) {
    if (!mounted.current) return
    timer.current = window.setTimeout(async () => {
      try {
        const run = await api.get<RepairRun>(`/data-sync/repairs/${id}`, { timeoutMs: 15000 })
        if (!mounted.current) return
        setRepair(run)
        if (run.status === "running" || run.status === "queued") watchRepair(id)
        else await check(true)
      } catch (reason) {
        setError(repairError(reason))
        setRepair(null)
      }
    }, 2000)
  }

  async function repairBlocked() {
    if (!plan || !report || !scope || running || busy || report.status !== "blocked") return
    setBusy(true)
    setError("")
    try {
      const accepted = await confirm({
        title: index === null ? "确认修复数据缺口" : `确认修复第 ${index + 1} 批`,
        description: `${scope}。完成后重新检查，其他批次需另行确认。`,
        confirmText: "开始修复",
        tone: "danger",
      })
      if (!accepted || !mounted.current) return
      const run = await api.post<RepairRun>(repairUrl(report.report_id, plan, index), {})
      setReport(null)
      setRepair(run)
      watchRepair(run.id)
    } catch (reason) {
      setReport(null)
      setError(repairError(reason))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="rounded border border-border p-3">
      <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <ClipboardCheck className="h-4 w-4" />
            <strong className="text-sm">研究数据就绪</strong>
            {report && <Badge variant="outline" className={levelClass(report.status === "blocked" ? "blocked" : report.status === "warning" ? "warning" : "not_evaluated")}>{report.status}</Badge>}
          </div>
          <p className="mt-1 text-xs text-muted-foreground">
            按当前项目、股票池、日期和策略字段检查。缺少披露或取回时间的旧记录需另行核实。
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" disabled={busy || running || !symbols.length} onClick={() => void check()}>
            {busy ? <Loader2 className="animate-spin" /> : <ClipboardCheck />}检查就绪
          </Button>
          <Button size="sm" disabled={busy || running || !current || !report || report.status !== "blocked"} onClick={() => void repairBlocked()}>
            <Wrench />确认修复
          </Button>
        </div>
      </div>

      {!symbols.length && <p className="text-xs text-amber-600">先在“常用参数”里填写股票池，再运行检查。</p>}
      {error && <p className="text-xs text-red-600">{error}</p>}

      {report && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <Badge variant="outline">{report.scope.symbols.length} 只股票</Badge>
            <span>{report.scope.start} — {report.scope.end}</span>
            <span>阻塞 {report.counts.blocked} · 警示 {report.counts.warning} · 未评估 {report.counts.not_evaluated}</span>
            <span className="font-mono">{report.rule_version}</span>
            {!report.complete && <Badge variant="outline">未完全评估</Badge>}
          </div>

          {plan && (
            <div className="space-y-2 rounded border border-border p-2 text-xs">
              <div>
                行情缺口 {sessions?.missing_keys ?? "未评估"} · 待核实 {sessions?.unknown_keys ?? "未评估"} ·
                行情目标 {plan.targets} · 总步骤 {plan.steps} · 批次 {plan.batches.length || Number(plan.steps > 0)}
              </div>
              {!plan.steps && <p>没有可自动修复的目标。</p>}
              {plan.batches.length > 0 && (
                <label className="flex items-center gap-2">仅执行所选批次
                  <select className="rounded border border-input bg-background p-1"
                    disabled={busy || running} value={index ?? ""}
                    onChange={event => setIndex(event.target.value === "" ? null : Number(event.target.value))}>
                    <option value="">请选择批次</option>
                    {plan.batches.map((batch, i) => (
                      <option key={i} value={i}>第 {i + 1} 批 · {batch.steps} 步 · {batch.targets} 个行情目标</option>
                    ))}
                  </select>
                </label>
              )}
              {scope && <p className="text-muted-foreground">{scope}</p>}
            </div>
          )}
          <ul className="max-h-72 space-y-1 overflow-auto text-xs">
            {report.findings.map((finding, index) => (
              <li key={`${finding.rule}-${index}`} className="flex gap-2 rounded border border-border p-2">
                <Badge variant="outline" className={levelClass(finding.level)}>{finding.level}</Badge>
                <div>
                  <div className="font-mono text-[11px] text-muted-foreground">{finding.rule}</div>
                  <div>{finding.message}</div>
                </div>
              </li>
            ))}
            {!report.findings.length && <li className="rounded border border-border p-2 text-muted-foreground">没有发现缺口。</li>}
          </ul>

          {report.unevaluated_rules.length > 0 && (
            <div className="text-xs text-muted-foreground">
              未评估：{report.unevaluated_rules.map((item) => item.rule).join("、")}
            </div>
          )}
        </div>
      )}

      {repair && (
        <div className="mt-2 rounded border border-border p-2 text-xs">
          <div className="flex items-center gap-2">
            <Badge variant="outline">{repair.status}</Badge>
            <span>{repair.status === "timeout" ? "等待超时，底层任务可能仍在运行，请先核对状态。" :
              repair.result?.message ?? (running ? "后台修复中…" : "请查看任务记录。")}</span>
          </div>
          {repair.result?.steps?.map((step) => (
            <div key={step.step_id} className="mt-1 text-muted-foreground">
              {step.status} · {step.message}
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
