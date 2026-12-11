import { useEffect, useMemo, useRef, useState } from "react"
import { ClipboardCheck, Loader2, Wrench } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { useConfirm } from "@/hooks/useConfirm"
import { api } from "@/lib/api"

interface Finding {
  rule: string
  level: "blocked" | "warning" | "not_evaluated"
  message: string
  evidence?: Record<string, unknown>
  remedy?: Record<string, unknown> | null
}

interface ReadinessReport {
  report_id: string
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
  result?: { status: string; steps: RepairStep[]; message: string } | null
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

export function ReadinessPanel({ projectId, start, end, symbols, requirements }: Props) {
  const confirm = useConfirm()
  const [report, setReport] = useState<ReadinessReport | null>(null)
  const [repair, setRepair] = useState<RepairRun | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const fields = useMemo(() => scopeFields(requirements), [requirements])
  const indexes = useMemo(() => asStrings(requirements.index_components), [requirements])
  const timer = useRef<number | null>(null)

  useEffect(() => () => {
    if (timer.current !== null) window.clearInterval(timer.current)
  }, [])

  async function check(keepRepair = false) {
    if (!symbols.length) return
    setBusy(true)
    setError("")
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
    if (timer.current !== null) window.clearInterval(timer.current)
    timer.current = window.setInterval(() => {
      void api.get<RepairRun>(`/data-sync/repairs/${id}`).then((current) => {
        setRepair(current)
        if (current.status !== "running") {
          if (timer.current !== null) window.clearInterval(timer.current)
          timer.current = null
          void check(true)
        }
      }).catch(() => undefined)
    }, 2000)
  }

  async function repairBlocked() {
    if (!report || report.status !== "blocked") return
    if (!await confirm({
      title: "修复 blocked 数据缺口",
      description: "只会请求报告里列出的数据集、股票和日期；修复完成后会用同一套规则重新检查。",
      confirmText: "开始修复",
      tone: "danger",
    })) return
    setBusy(true)
    setError("")
    try {
      const run = await api.post<RepairRun>(
        `/data-sync/readiness/${report.report_id}/repair?confirm_repair=true`,
        {},
      )
      setRepair(run)
      watchRepair(run.id)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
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
            按项目、股票池、日期和策略声明的字段检查；不会自动扫描，也不会使用决策日之后的信息。
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" disabled={busy || !symbols.length} onClick={() => void check()}>
            {busy ? <Loader2 className="animate-spin" /> : <ClipboardCheck />}检查就绪
          </Button>
          <Button size="sm" disabled={busy || !report || report.status !== "blocked"} onClick={() => void repairBlocked()}>
            <Wrench />修复 blocked 缺口
          </Button>
        </div>
      </div>

      {!symbols.length && <p className="text-xs text-amber-600">先在“常用参数”里填写股票池，再运行检查。</p>}
      {error && <p className="text-xs text-red-600">检查失败：{error}</p>}

      {report && (
        <div className="space-y-2">
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <Badge variant="outline">{report.scope.symbols.length} 只股票</Badge>
            <span>{report.scope.start} — {report.scope.end}</span>
            <span>阻塞 {report.counts.blocked} · 警示 {report.counts.warning} · 未评估 {report.counts.not_evaluated}</span>
            <span className="font-mono">{report.rule_version.split(":")[0]}</span>
            {!report.complete && <Badge variant="outline">未完全评估</Badge>}
          </div>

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
            <span>{repair.result?.message ?? "后台修复中…"}</span>
          </div>
          {repair.result?.steps.map((step) => (
            <div key={step.step_id} className="mt-1 text-muted-foreground">
              {step.status} · {step.message}
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
