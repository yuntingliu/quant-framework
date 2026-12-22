import { useCallback, useEffect, useState } from "react"
import { api } from "@/lib/api"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"

interface Run { session: string; job_id: string; status: string; progress: number; total: number; failure?: string }
interface Plan { provider: string; recipe_id: string; schedule: {timezone: string; opens: string; closes: string; sessions: string[]; catch_up: boolean}; id: string; enabled: boolean; source_revision: string; next_execution: string | null; last_success: string | null; history: Run[] }

export function SyncPlans({ projectId, revision }: { projectId: string; revision: string }) {
  const [plans, setPlans] = useState<Plan[]>([])
  const [sessions, setSessions] = useState("")
  const [provider, setProvider] = useState("rq")
  const [timezone, setTimezone] = useState("Asia/Shanghai")
  const [opens, setOpens] = useState("16:00")
  const [closes, setCloses] = useState("23:59")
  const [catchUp, setCatchUp] = useState(false)
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)
  const refresh = useCallback(async () => {
    setPlans(await api.get<Plan[]>("/data-sync/plans?project_id=" + encodeURIComponent(projectId)))
  }, [projectId])
  useEffect(() => {
    const fetch = () => { void refresh().catch((e: Error) => setError(e.message)) }
    fetch()
    const timer = window.setInterval(fetch, 10000)
    return () => window.clearInterval(timer)
  }, [refresh])
  async function perform(action: () => Promise<unknown>) {
    setBusy(true)
    try { await action(); await refresh(); setError("") }
    catch (e) { setError(e instanceof Error ? e.message : String(e)) }
    finally { setBusy(false) }
  }
  return <details className="rounded border border-border p-3">
    <summary>交易日更新计划</summary>
    <div className="grid gap-2 py-3">
      <label>交易日期（YYYY-MM-DD，多个日期用逗号分隔）
        <Input value={sessions} onChange={e => setSessions(e.target.value)} /></label>
      <div className="flex flex-wrap gap-2">
        <label>数据源标识<Input value={provider} onChange={e => setProvider(e.target.value)} /></label>
        <label>时区<Input value={timezone} onChange={e => setTimezone(e.target.value)} /></label>
        <label>开始时间<Input type="time" value={opens} onChange={e => setOpens(e.target.value)} /></label>
        <label>结束时间<Input type="time" value={closes} onChange={e => setCloses(e.target.value)} /></label>
      </div>
      <label><input type="checkbox" checked={catchUp} onChange={e => setCatchUp(e.target.checked)} /> 在后续交易窗口补跑错过的日期</label>
      <Button disabled={busy || !sessions.trim()} onClick={() => void perform(() => api.post("/data-sync/plans", {
        project_id: projectId, provider, source_revision: revision, confirm_write: true,
        schedule: { sessions: sessions.trim().split(/[,，\s]+/), timezone, opens, closes, catch_up: catchUp },
      }))}>保存计划（暂停状态）</Button>
      {error && <p role="alert">{error}</p>}
      {plans.map(plan => <section key={plan.id} className="space-y-1 border-t pt-2">
        <p>计划 {plan.id.slice(0,8)} · 配方版本 {plan.source_revision.slice(0,8)} · {plan.enabled ? "已启用" : "已暂停"}</p>
        <p>{plan.recipe_id} · {plan.provider} · {plan.schedule.timezone} · {plan.schedule.opens} – {plan.schedule.closes} · {plan.schedule.catch_up ? "启用补跑" : "跳过错过的交易日"}</p>
        <details><summary>已保存的交易日期</summary>{plan.schedule.sessions.join(", ")}</details>
        <p>下次执行 {plan.next_execution ?? "无"} · 最近成功 {plan.last_success ?? "无"}</p>
        <Button disabled={busy} onClick={() => void perform(() => api.post("/data-sync/plans/" + plan.id + "/enabled", {
          enabled: !plan.enabled, confirm_python_execution: !plan.enabled,
        }))}>{plan.enabled ? "暂停后续执行" : "启用并允许按计划执行已保存的配方"}</Button>
        {plan.history.map(run => <p key={run.job_id}>{run.session} · {run.job_id.slice(0,8)} · {run.status} · {run.total ? `${run.progress}/${run.total}` : run.progress ? `已发布 ${run.progress} 批` : "等待进度"} {run.failure}
          {plan.history.find(item => item.session === run.session)?.job_id === run.job_id && ["failed","cancelled","interrupted"].includes(run.status) &&
            <Button disabled={busy} onClick={() => void perform(() => api.post("/data-sync/plans/" + plan.id + "/jobs/" + run.job_id + "/resume", { confirm_python_execution: true }))}>恢复此交易日</Button>}
          {["queued","running"].includes(run.status) && <Button disabled={busy} onClick={() => void perform(() => api.post("/data-sync/jobs/" + run.job_id + "/cancel", {}))}>取消任务</Button>}
        </p>)}
      </section>)}
    </div>
  </details>
}
