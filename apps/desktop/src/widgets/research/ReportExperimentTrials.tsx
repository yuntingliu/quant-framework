import { useEffect, useState } from "react"

import { api } from "@/lib/api"

interface TrialRecord {
  id: string
  experiment_id: string
  candidate_id: string
  stage: string
  fold_index: number | null
  execution_status: string
  start_date: string
  end_date: string
  backtest_id: string | null
  total_return: number | null
}

const labels: Record<string, string> = {
  training: "训练", validation: "验证", test: "测试", planned: "待运行", queued: "排队中",
  running: "运行中", succeeded: "已完成", failed: "失败", cancelled: "已取消", interrupted: "已中断",
}

export function ReportExperimentTrials({ projectId, experimentId, trialId, openBacktest, zh }: {
  projectId: string
  experimentId: string
  trialId?: string
  openBacktest: (id: string) => void
  zh: boolean
}) {
  const [trials, setTrials] = useState<TrialRecord[] | null>(null)
  const [error, setError] = useState("")
  useEffect(() => {
    let current = true
    const scope = new URLSearchParams({ project_id: projectId })
    if (trialId) scope.set("trial_id", trialId)
    const path = `/experiments/${encodeURIComponent(experimentId)}/trial-results?${scope}`
    void api.get<TrialRecord[]>(path).then(records => {
      if (current) setTrials(records)
    }).catch((reason: Error) => { if (current) setError(reason.message) })
    return () => { current = false }
  }, [projectId, experimentId, trialId])
  return <section className="px-3 py-2" aria-label={zh ? "实验结果" : "Experiment results"}>
    <p className="mb-2 break-all text-xs">{projectId} · {zh ? "实验" : "Experiment"} <code>{experimentId}</code></p>
    {error ? <p role="alert">{error}</p> : trials === null ? <p role="status">{zh ? "正在读取…" : "Loading…"}</p> :
      !trials.length ? <p>{zh ? "未找到试验记录" : "No recorded trials found"}</p> :
      <div className="analytics-table-wrap"><table className="analytics-table compact">
        <thead><tr>{(zh ? ["试验 / 候选", "阶段", "样本", "状态", "累计收益", "回测"] :
          ["Trial / candidate", "Stage", "Sample", "Status", "Total return", "Backtest"]).map(title => <th key={title}>{title}</th>)}</tr></thead>
        <tbody>{trials.map(({ backtest_id: backtestId, ...trial }) => <tr key={trial.id}>
          <td><code className="select-all">{trial.id}</code> · {trial.candidate_id}</td>
          <td>{zh ? labels[trial.stage] ?? trial.stage : trial.stage}{trial.fold_index != null && ` · ${zh ? "折" : "fold"} ${trial.fold_index}`}</td>
          <td>{trial.start_date} – {trial.end_date}</td>
          <td>{zh ? labels[trial.execution_status] ?? trial.execution_status : trial.execution_status}</td>
          <td>{trial.total_return == null ? "—" : `${(trial.total_return * 100).toFixed(2)}%`}</td>
          <td>{backtestId ? <button type="button" className="report-evidence-open" onClick={() => openBacktest(backtestId)}>{backtestId}</button> : "—"}</td>
        </tr>)}</tbody>
      </table></div>}
  </section>
}
