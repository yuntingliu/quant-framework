import assert from "node:assert/strict"
import { test } from "node:test"

import { compareReportReferences, reportEvidence, reportFilterStatus, reportReferenceKey, reportReferenceLabel, reportReferenceSignature, type ReportReference } from "../src/workspace/reportEvidence.ts"
import { parseWorkspaceReportNode, type AgentResearchResult } from "../src/workspace/researchResults.ts"

const result: AgentResearchResult = {
  id: "report-1", version: 1, reportId: "report-1", kind: "document", title: "Momentum",
  markdown: "# Momentum", sources: [], provenance: {
    projectId: "research",
    references: [
      { kind: "strategy_package", revision: 3 },
      { kind: "factor_evidence", id: "evidence-1" },
      { kind: "data_manifest" },
    ],
  },
}

test("report evidence parses canonical references and stable labels", () => {
  const parsed = reportEvidence(result)
  assert.equal(parsed.projectId, "research")
  assert.equal(parsed.references.length, 3)
  assert.equal(reportReferenceLabel(parsed.references[0], true), "策略包 v3")
  assert.equal(reportReferenceKey(parsed.references[1]), "factor_evidence:evidence-1:")
  assert.equal(reportFilterStatus(result), "manifest_unavailable")
})

test("missing references remain unlinked rather than verified", () => {
  assert.equal(reportFilterStatus({ ...result, provenance: {} }), "unlinked")
})

test("workspace report nodes preserve evidence metadata", () => {
  const parsed = parseWorkspaceReportNode({
    id: "report-1", type: "document", description: "AlphaLab quantitative report",
    label: "Momentum", updatedAt: "2026-01-01T00:00:00Z",
    values: { content: "# Momentum", data: { provenance: result.provenance } },
  })
  assert.ok(parsed)
  assert.equal(reportEvidence(parsed).projectId, "research")
  assert.equal(reportEvidence(parsed).references.length, 3)
})

test("report comparison distinguishes frozen code and execution settings from run IDs", () => {
  const strategy: ReportReference = { kind: "strategy_package", revision: 3 }
  const first: ReportReference = {
    kind: "backtest", id: "run-1", details: { strategy_revision: 3, validation_revision: 2, config_yaml: "cost: 0.01" },
  }
  const second: ReportReference = {
    ...first, id: "run-2", details: { ...first.details, config_yaml: "cost: 0.02" },
  }
  assert.equal(reportReferenceSignature([strategy, first], "code"), reportReferenceSignature([second, strategy], "code"))
  assert.notEqual(reportReferenceSignature([first], "settings"), reportReferenceSignature([second], "settings"))
  const changed = { ...second, details: { ...second.details, strategy_revision: 4 } }
  assert.notEqual(reportReferenceSignature([first], "code"), reportReferenceSignature([changed], "code"))
})

type RunDetails = NonNullable<ReportReference["details"]>

function savedRun(revision: number, overrides: Partial<RunDetails> = {}): ReportReference {
  return {
    kind: "backtest", status: "verified", id: `run-${revision}`,
    details: {
      strategy_revision: revision, strategy_source_sha256: `source-${revision}`,
      validation_revision: 1, validation_source_sha256: "validation",
      start_date: "2024-01-01", end_date: "2024-06-30",
      data_manifest: { id: "snapshot-A" }, config_yaml: "", settings_sha256: "base-settings",
      ...overrides,
    },
  }
}

const snapshot: ReportReference = { kind: "data_manifest", status: "verified", id: "snapshot-A" }

test("swapping conditions between saved runs changes the report comparison", () => {
  const swaps: Array<[Partial<RunDetails>, Partial<RunDetails>]> = [
    [{ config_yaml: "commission_bps: 0" }, { config_yaml: "commission_bps: 10" }],
    [{ settings_sha256: "settings-A" }, { settings_sha256: "settings-B" }],
    [{ start_date: "2024-01-01" }, { start_date: "2024-02-01" }],
    [{ validation_revision: 1, validation_source_sha256: "X" }, { validation_revision: 2, validation_source_sha256: "Y" }],
    [{ data_manifest: { id: "snapshot-A" } }, { data_manifest: { id: "snapshot-B" } }],
  ]
  for (const [a, b] of swaps) {
    const manifests = a.data_manifest ? [snapshot, { ...snapshot, id: "snapshot-B" }] : [snapshot]
    const left = [savedRun(1, a), savedRun(2, b), ...manifests]
    const swapped = [savedRun(1, b), savedRun(2, a), ...manifests]
    assert.match(compareReportReferences(left, swapped, false), /combinations.*differ/)
    const replayed = [{ ...savedRun(2, b), id: "replay-2" }, { ...savedRun(1, a), id: "replay-1" }, ...manifests]
    assert.match(compareReportReferences(left, replayed, false), /snapshots match/)
  }
})

test("matching incomplete records cannot establish matching backtest conditions", () => {
  for (const missing of [{ data_manifest: null }, { end_date: null }, { settings_sha256: null }, { validation_source_sha256: undefined }]) {
    const refs = [savedRun(1, missing), snapshot]
    assert.match(compareReportReferences(refs, refs, false), /could not be verified/)
  }
})
