import type { AgentResearchResult } from "./researchResults"

export type ReportReferenceKind = "strategy_package" | "validation_package" | "factor_evidence" | "recipe_revision" | "backtest" | "data_manifest" | "experiment" | "trial"
export interface ReportReference {
  kind: ReportReferenceKind
  id?: string
  revision?: number
  status?: "verified" | "missing" | "unavailable" | "not_linked" | "mismatch"
  label?: string
  source_sha256?: string
  factor_status?: string
  factor_path?: string
  reason?: string
  issues?: { kind: string; actual_revision: number | null; message: string }[]
  details?: {
    experiment_id?: string
    execution_status?: string
    trial_count?: number
    datasets?: string[]
    captured_at?: string
    partition_count?: number
    backtest_id?: string
    sample?: { universe?: string; start_date?: string; end_date?: string }
    summary?: { mean_rank_ic?: number | null }
    strategy_revision?: number
    validation_revision?: number
    strategy_source_sha256?: string
    validation_source_sha256?: string
    start_date?: string | null
    end_date?: string | null
    total_return?: number | null
    data_manifest?: { id: string } | null
    settings_sha256?: string | null
    config_yaml?: string
  }
}
export interface ReportEvidence {
  projectId?: string
  references: ReportReference[]
}
export interface ReportEvidenceValidation {
  project_id: string
  status: "verified" | "incomplete"
  references: ReportReference[]
}

const kinds: Record<ReportReferenceKind, [string, string]> = {
  strategy_package: ["策略包", "Strategy package"],
  validation_package: ["验证包", "Validation package"],
  factor_evidence: ["因子证据", "Factor evidence"],
  recipe_revision: ["配方修订", "Recipe revision"],
  backtest: ["回测", "Backtest"],
  data_manifest: ["数据清单", "Data manifest"],
  experiment: ["实验", "Experiment"],
  trial: ["试验", "Trial"],
}

export function reportEvidence(result: AgentResearchResult): ReportEvidence {
  const provenance = result.provenance ?? {}
  const references = Array.isArray(provenance.references)
    ? (provenance.references as ReportReference[]).map(item => ({ kind: item.kind, id: item.id, revision: item.revision, factor_status: item.factor_status, factor_path: item.factor_path }))
    : []
  const explicitProject = provenance.projectId ?? provenance.project_id
  return {
    projectId: typeof explicitProject === "string" ? explicitProject : undefined,
    references: references.filter(item => item && typeof item.kind === "string"),
  }
}

export function reportReferenceLabel(reference: ReportReference, zh: boolean): string {
  if (reference.label) return reference.label
  const [zhLabel, enLabel] = kinds[reference.kind] ?? [reference.kind, reference.kind]
  const suffix = reference.revision ? ` ${reference.kind === "factor_evidence" ? "r" : "v"}${reference.revision}` : reference.id ? ` ${reference.id}` : ""
  return `${zh ? zhLabel : enLabel}${suffix}`
}

export function reportReferenceKey(reference: ReportReference): string {
  return `${reference.kind}:${reference.id ?? ""}:${reference.revision ?? ""}`
}

export function reportFilterStatus(result: AgentResearchResult): "linked" | "unlinked" | "manifest_unavailable" {
  const { references } = reportEvidence(result)
  if (references.some(item => item.kind === "data_manifest" && !item.id)) return "manifest_unavailable"
  return references.length ? "linked" : "unlinked"
}

export function reportReferenceSignature(
  references: ReportReference[],
  category: "code" | "sample" | "settings",
): string {
  const values = references.flatMap<Array<string | number | null | undefined>>(reference => {
    if (category === "sample") {
      const sample = reference.details?.sample
      return sample ? [[sample.universe, sample.start_date, sample.end_date]] : []
    }
    if (category === "settings") {
      return reference.kind === "backtest" ? [[reference.details?.settings_sha256, reference.details?.config_yaml]] : []
    }
    if (reference.kind === "backtest") {
      return [
        ["run_strategy", reference.details?.strategy_revision, reference.details?.strategy_source_sha256],
        ["run_validation", reference.details?.validation_revision, reference.details?.validation_source_sha256],
      ]
    }
    return ["strategy_package", "validation_package", "factor_evidence", "recipe_revision"].includes(reference.kind)
      ? [[reference.kind, reference.revision, reference.source_sha256]] : []
  })
  return JSON.stringify([...new Set(values.map(value => JSON.stringify(value)))].sort())
}

function backtestConditions(references: ReportReference[]): string | null {
  const runs: string[] = []
  for (const reference of references) {
    if (reference.kind !== "backtest") continue
    const details = reference.details
    if (!details?.strategy_revision || !details.strategy_source_sha256 || !details.validation_revision || !details.validation_source_sha256
      || !details.start_date || !details.end_date || !details.data_manifest?.id || !(details.settings_sha256 || details.config_yaml?.trim())) {
      return null
    }
    runs.push(JSON.stringify([
      details.strategy_revision, details.strategy_source_sha256, details.validation_revision, details.validation_source_sha256,
      details.start_date, details.end_date, details.settings_sha256, details.config_yaml || null, details.data_manifest.id,
    ]))
  }
  return runs.length ? JSON.stringify(runs.sort()) : null
}

export function compareReportReferences(leftReferences: ReportReference[], rightReferences: ReportReference[], zh: boolean): string {
  if (!leftReferences.length || !rightReferences.length) return zh ? "一方或双方没有已验证的结构化证据；不能直接比较结论。" : "Verified structured evidence is missing on one or both sides; conclusions are not directly comparable."
  if ([...leftReferences, ...rightReferences].some(reference => reference.status !== "verified")) {
    return zh ? "存在版本不匹配、缺失或不可用引用；请先核对证据。" : "Some references conflict, are missing, or are unavailable. Check the evidence first."
  }
  if (reportReferenceSignature(leftReferences, "code") !== reportReferenceSignature(rightReferences, "code")) {
    return zh ? "引用的源码版本不同，请分别解读结果。" : "Referenced source versions differ. Interpret results separately."
  }
  if (reportReferenceSignature(leftReferences, "sample") !== reportReferenceSignature(rightReferences, "sample")) {
    return zh ? "样本股票池或日期不同，请分别解读结果。" : "Universe or sample dates differ. Interpret results separately."
  }
  if (reportReferenceSignature(leftReferences, "settings") !== reportReferenceSignature(rightReferences, "settings")) {
    return zh ? "回测成本或执行设置不同，请分别解读结果。" : "Costs or execution settings differ. Interpret results separately."
  }
  const manifests = (refs: typeof leftReferences) => Array.from(new Set(refs
    .filter(ref => ref.kind === "data_manifest" && ref.status === "verified").map(ref => ref.id))).sort()
  const leftManifests = manifests(leftReferences)
  const rightManifests = manifests(rightReferences)
  if (!leftManifests.length || !rightManifests.length) {
    return zh ? "一方或双方缺少已验证的数据清单。" : "One or both reports lack a verified data manifest."
  }
  if (JSON.stringify(leftManifests) !== JSON.stringify(rightManifests)) {
    return zh ? "数据快照不同，请分别解读结果。" : "Data snapshots differ. Interpret results separately."
  }
  const leftRuns = backtestConditions(leftReferences)
  const rightRuns = backtestConditions(rightReferences)
  if (leftRuns === null || rightRuns === null) {
    return zh ? "部分回测缺少可核对的运行条件。" : "Some backtest conditions could not be verified."
  }
  if (leftRuns !== rightRuns) {
    return zh ? "各次回测的代码版本、日期、执行设置或快照组合不同。" : "The combinations of code versions, dates, execution settings and snapshots differ across backtests."
  }
  return zh ? "已核对双方的代码版本、样本、设置和数据快照。" : "Recorded code versions, samples, settings, and snapshots match."
}
