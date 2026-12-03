import { useMemo, useState, type ReactNode } from "react"

import type { ResearchProvenance, SnapshotPartition } from "@/lib/api"

const PAGE_SIZE = 10

function EvidenceList<T>({ title, rows, render }: { title: string; rows: T[]; render: (row: T) => ReactNode }) {
  const [page, setPage] = useState(0)
  const pages = Math.ceil(rows.length / PAGE_SIZE)
  return <section className="mt-2">
    <div className="flex flex-wrap items-center gap-2">
      <strong>{title}（{rows.length}）</strong>
      {pages > 1 && <nav aria-label={title} className="flex items-center gap-2">
        <button type="button" disabled={!page} onClick={() => setPage(page - 1)}>上一页</button>
        <span>{page + 1} / {pages}</span>
        <button type="button" disabled={page + 1 >= pages} onClick={() => setPage(page + 1)}>下一页</button>
      </nav>}
    </div>
    <ul className="divide-y">{rows.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).map((row, i) =>
      <li key={page * PAGE_SIZE + i} className="break-all py-1">{render(row)}</li>)}</ul>
  </section>
}

function acquisitionText(info: SnapshotPartition["acquisition"]) {
  if (info?.status !== "recorded") return "采集配方未记录"
  const hashes = info.recipe_versions?.join("、") || "未知"
  return `采集配方 ${hashes}${info.includes_unattributed_writes ? "（含来源未知的写入）" : ""} · 最近写入 ${info.written_at}`
}

function EvidenceBody({ provenance }: { provenance: ResearchProvenance }) {
  const manifest = provenance.data?.manifest
  const files = manifest?.files
  const acquisition = useMemo(() => new Map(files?.map(file => [file.path, file.acquisition])), [files])
  const trace = provenance.data_read_trace?.version === 1 &&
    provenance.data_read_trace.data_manifest_id === provenance.data_manifest_id ? provenance.data_read_trace : undefined
  const versions = [
    provenance.strategy_source_package?.revision && `策略 r${provenance.strategy_source_package.revision}`,
    provenance.validation_source_package?.revision && `验证 r${provenance.validation_source_package.revision}`,
    provenance.code?.commit && `引擎 ${provenance.code.commit}${provenance.code.dirty ? "（含本地改动）" : ""}`,
    provenance.environment?.python && `Python ${provenance.environment.python}`,
  ].filter(Boolean)
  return <div className="mt-1">
    {versions.length > 0 && <p className="break-all">{versions.join(" · ")}</p>}
    <p>提交时配方 <code className="select-all break-all">{provenance.recipe_version?.source_sha256 ?? "未记录"}</code></p>
    {manifest && <p>快照清单 v{manifest.version} · 捕获时间 {manifest.captured_at}</p>}
    {trace
      ? <p>检查过覆盖信息的分区 {trace.coverage_partitions.length} 个</p>
      : <p>这次回测未记录实际读取范围。</p>}
    <EvidenceList title={trace ? "实际读取分区" : "快照收录分区"} rows={trace?.partitions ?? files ?? []} render={file =>
      <><code className="select-all">{file.path}</code><br />
        SHA-256 <code className="select-all">{file.sha256}</code><br />
        {acquisitionText(acquisition.get(file.path))}</>} />
    {trace && <EvidenceList title="查询日期范围" rows={trace.queries} render={query =>
      <><code>{query.operation}</code>
        {(query.start_quarter || query.start) && <span> · 请求 {query.start_quarter ?? query.start} 至 {query.end_quarter ?? query.end}</span>}
        {query.asof_date && <span> · 截至 {query.asof_date}</span>}
        {!query.start && !query.start_quarter && !query.asof_date && <span> · 未限定日期</span>}
        {query.returned_range
          ? <span> · 返回 {query.returned_range.column} {query.returned_range.start} 至 {query.returned_range.end}</span>
          : query.returned_range === null && <span> · 无返回日期</span>}</>} />}
  </div>
}

export function SnapshotEvidence({ provenance }: { provenance: ResearchProvenance }) {
  const [open, setOpen] = useState(false)
  return <details className="col-span-full min-w-0 text-xs text-muted-foreground"
    onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer">分区、查询范围与配方</summary>
    {open && <EvidenceBody provenance={provenance} />}
  </details>
}
