interface RangeSummary {
  steps: number
  targets: number
  symbols: number
  datasets: string[]
  start: string
  end: string
}

export interface RepairPreview extends RangeSummary {
  digest: string
  batches: RangeSummary[]
}

export function selection(plan: RepairPreview | undefined, index: number | null) {
  if (!plan?.steps) return null
  if (!plan.batches.length) return index === null ? plan : null
  return index !== null && Number.isInteger(index) ? plan.batches[index] ?? null : null
}

export function repairUrl(id: string, plan: RepairPreview, index: number | null) {
  if (!selection(plan, index)) throw new Error("请选择有效批次")
  const params = new URLSearchParams({ confirm_repair: "true", plan_digest: plan.digest })
  if (index !== null) params.set("batch_index", String(index))
  return `/data-sync/readiness/${encodeURIComponent(id)}/repair?${params}`
}

export function repairError(reason: unknown) {
  const status = (reason as { status?: number } | null)?.status
  const detail = reason instanceof Error ? reason.message : String(reason)
  if (status === 409) return `任务占用或计划过期，请稍后重新检查。${detail}`
  if (status === 422 || status === 404) return `报告或批次无效，请重新检查。${detail}`
  return `请确认后台任务状态后再试。${detail}`
}
