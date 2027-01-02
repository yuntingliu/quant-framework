import { useEffect, useMemo, useState } from "react"
import { CartesianGrid, Legend, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"
import { AlertTriangle, Pause, Play, RotateCcw } from "lucide-react"
import { Button } from "@/components/ui/button"
import { betAlarm, meetingAt, sparkline, type Meeting, type MeetingPod, type PodShopEvidence } from "@/lib/podShop"
import { AXIS_TICK, TOOLTIP_STYLE, percent, podIdea, podName, signed, type Translate } from "./format"

function why(row: MeetingPod | undefined, equal: number, L: Translate): string {
  if (!row || row.status === "waiting") return L("历史太短，无法判断，因此平均分配。", "Too little history to judge, so the money is split equally.")
  const parts = [L(
    `实测能力 ${signed(row.measured_skill, 2)}，因记录较短而拉近零，记为 ${signed(row.doubted_skill, 2)}。`,
    `Measured skill ${signed(row.measured_skill, 2)}, pulled toward zero to ${signed(row.doubted_skill, 2)} because the record is short.`)]
  if (row.seat_size > 1) parts.push(L("与走势相同的团队共用一个席位。", "It shares a seat with a pod that moves like it."))
  if (row.share > equal * 1.05) parts.push(L("与其他团队相比，它获得的资金多于平均份额。", "Compared with the others, it earns more than an equal split."))
  else if (row.share < equal * 0.95) parts.push(L("与其他团队相比，它获得的资金少于平均份额。", "Compared with the others, it earns less than an equal split."))
  return parts.join(" ")
}

function PodRows({ data, at, meeting, picked, onPick, L }: {
  data: PodShopEvidence; at: number; meeting: Meeting | null; picked: string; onPick: (id: string) => void; L: Translate
}) {
  const names = useMemo(() => data.pods.map(pod => pod.id), [data])
  const range = useMemo(() => {
    const all = names.flatMap(id => data.fund.pod_paths[id])
    return [Math.min(...all), Math.max(...all)]
  }, [data, names])
  const top = useMemo(() => Math.max(...names.flatMap(id => data.fund.desk_money[id])), [data, names])
  return <div className="overflow-x-auto"><table className="w-full min-w-[560px] text-xs [&_td]:px-2 [&_td]:py-1.5 [&_th]:px-2 [&_th]:py-1.5">
    <thead><tr className="text-left text-muted-foreground"><th>{L("团队", "Pod")}</th><th>{L("相对市场的表现", "Result against the market")}</th><th className="text-right">{L("累计", "So far")}</th><th className="w-[36%]">{L("获得的资金", "Money it holds")}</th></tr></thead>
    <tbody>{data.pods.map(pod => {
      const path = data.fund.pod_paths[pod.id].slice(0, at + 1), share = data.fund.desk_money[pod.id][at]
      const row = meeting?.pods.find(item => item.pod === pod.id)
      return <tr key={pod.id} className={`border-t border-border ${picked === pod.id ? "bg-secondary" : ""}`}>
        <td><button type="button" className="text-left font-medium hover:underline" aria-pressed={picked === pod.id} onClick={() => onPick(pod.id)}>{podName(pod, L)}</button>
          {row && row.seat_size > 1 && <span className="ml-1.5 text-muted-foreground">{L("共用席位", "shared seat")}</span>}</td>
        <td><svg viewBox="0 0 120 24" className="h-6 w-28" role="img" aria-label={`${pod.name}: ${signed((path.at(-1)! - 1) * 100, 0)}%`}>
          <polyline fill="none" stroke="hsl(var(--muted-foreground))" strokeWidth="1.5" points={sparkline(path, 120, 22, range[0], range[1])} /></svg></td>
        <td className="text-right font-mono tabular-nums">{signed((path.at(-1)! - 1) * 100, 0)}%</td>
        <td><div className="flex items-center gap-2"><div className="h-2.5 flex-1 rounded-sm bg-secondary"><div className="pod-share h-full rounded-sm" style={{ width: `${Math.min(100, share / top * 100)}%` }} /></div>
          <span className="w-9 text-right font-mono tabular-nums">{percent(share, 0)}</span></div></td>
      </tr>
    })}</tbody></table></div>
}

function CrossingPanel({ data, L }: { data: PodShopEvidence; L: Translate }) {
  const example = data.crossing_example, saved = data.periods.unseen.crossing
  return <section className="space-y-3 rounded-lg border border-border bg-card p-4">
    <div><h3 className="text-sm font-semibold">{L("内部撮合", "Trades that never reach the market")}</h3>
      <p className="mt-1 max-w-prose text-xs text-muted-foreground">{L(
        `一个团队买入而另一个团队卖出同一股票时，基金先在内部撮合。在未见过的时期，这减少了 ${percent(saved.trading_avoided, 0)} 的交易。`,
        `When one pod buys a stock that another sells, the fund swaps the shares inside. On unseen data this avoided ${percent(saved.trading_avoided, 0)} of trading.`)}</p></div>
    <div className="overflow-x-auto"><table className="w-full min-w-[480px] text-xs [&_td]:px-2 [&_td]:py-1.5 [&_th]:px-2 [&_th]:py-1.5">
      <thead><tr className="text-left text-muted-foreground"><th>{example.date}</th><th>{L("团队买入", "Pods buying")}</th><th>{L("团队卖出", "Pods selling")}</th><th className="text-right">{L("内部撮合", "Swapped inside")}</th></tr></thead>
      <tbody>{example.stocks.slice(0, 5).map(item => {
        const side = (sign: number) => Object.entries(item.orders).filter(([, value]) => value * sign > 0.0002).map(([name]) => podName({ name }, L)).join(L("、", ", ")) || "—"
        const share = item.crossed / (item.crossed + Math.abs(item.sent))
        return <tr key={item.stock} className="border-t border-border"><td className="font-mono">{item.stock}</td><td>{side(1)}</td><td>{side(-1)}</td><td className="text-right font-mono tabular-nums">{percent(share, 0)}</td></tr>
      })}</tbody></table></div>
  </section>
}

export function TradingFloor({ data, L }: { data: PodShopEvidence; L: Translate }) {
  const last = data.fund.dates.length - 1
  const split = data.fund.dates.findIndex(day => day > data.split)
  const [at, setAt] = useState(split - 1)
  const [playing, setPlaying] = useState(false)
  const [picked, setPicked] = useState("quiet")
  useEffect(() => {
    if (!playing) return
    const timer = window.setInterval(() => setAt(value => {
      if (value >= last) { setPlaying(false); return value }
      return value + 1
    }), 120)
    return () => window.clearInterval(timer)
  }, [playing, last])
  const day = data.fund.dates[at], meeting = meetingAt(data.fund.meetings, day)
  const chart = useMemo(() => data.fund.dates.map((date, i) => ({
    date, desk: i <= at ? data.fund.equity.desk[i] : null, equal: i <= at ? data.fund.equity.equal[i] : null,
  })), [data, at])
  const equal = 1 / data.pods.length, unseen = day > data.split
  const gap = data.fund.equity.desk[at] / data.fund.equity.equal[at] - 1
  const chosen = data.pods.find(pod => pod.id === picked)!
  return <div className="space-y-4">
    <section className="space-y-3 rounded-lg border border-border bg-card p-4">
      <div className="flex flex-wrap items-center gap-3">
        <Button size="sm" onClick={() => { if (at >= last) setAt(0); setPlaying(value => !value) }}>{playing ? <Pause /> : <Play />}{playing ? L("暂停", "Pause") : L("播放", "Play")}</Button>
        <Button size="sm" variant="ghost" onClick={() => { setPlaying(false); setAt(0) }}><RotateCcw />{L("从头开始", "Restart")}</Button>
        <input type="range" min={0} max={last} value={at} aria-label={L("日期", "Date")} aria-valuetext={day} className="min-w-40 flex-1" onChange={event => { setPlaying(false); setAt(Number(event.target.value)) }} />
        <span className="w-24 text-right font-mono text-sm tabular-nums">{day}</span>
        <span className={`rounded px-2 py-0.5 text-xs font-medium ${unseen ? "bg-primary/10 text-primary" : "bg-secondary text-secondary-foreground"}`}>{unseen ? L("未见过的数据", "Unseen data") : L("已见过的数据", "Seen data")}</span>
      </div>
      <dl className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
        {[[L("经理分配的基金", "Desk's fund"), data.fund.equity.desk[at].toFixed(2)], [L("平均分配的基金", "Equal split"), data.fund.equity.equal[at].toFixed(2)],
          [L("经理的差距", "Desk against equal split"), `${signed(gap * 100, 1)}%`], [L("真正独立的押注", "Really separate bets"), meeting?.real_bets != null ? `${meeting.real_bets.toFixed(1)} / ${data.pods.length}` : "—"]]
          .map(([label, value]) => <div key={label}><dt className="text-muted-foreground">{label}</dt><dd className="font-mono text-lg tabular-nums">{value}</dd></div>)}
      </dl>
      {betAlarm(meeting) && <p role="status" className="flex items-start gap-2 text-xs text-amber-800 dark:text-amber-300"><AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
        {L("资金集中在走势相似的团队上。该警报是在看到结果后才加入的，未经检验。", "The money sits in pods that move together. This alarm was added after the results were known, so it is untested.")}</p>}
    </section>
    <div className="grid gap-4 xl:grid-cols-[1.25fr_1fr]">
      <section className="rounded-lg border border-border bg-card p-4"><h3 className="mb-2 text-sm font-semibold">{L("交易大厅", "The pods")}</h3>
        <PodRows data={data} at={at} meeting={meeting} picked={picked} onPick={setPicked} L={L} />
        <p className="mt-3 max-w-prose text-xs" aria-live="polite"><strong>{podName(chosen, L)}{L("。", ".")}</strong> {podIdea(chosen, L)} {why(meeting?.pods.find(row => row.pod === picked), equal, L)}</p>
      </section>
      <section className="rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("1 元变成多少", "What 1 yuan became")}</h3>
        <div className="mt-3 h-72 xl:h-[27rem]"><ResponsiveContainer width="100%" height="100%"><LineChart data={chart} margin={{ top: 16, right: 12, bottom: 4, left: 0 }}>
          <CartesianGrid stroke="hsl(var(--border))" vertical={false} />
          <XAxis dataKey="date" tick={AXIS_TICK} minTickGap={52} tickFormatter={value => String(value).slice(0, 7)} />
          <YAxis domain={[0.5, 1.1]} ticks={[0.5, 0.6, 0.7, 0.8, 0.9, 1, 1.1]} tick={AXIS_TICK} width={36} tickFormatter={value => Number(value).toFixed(1)} />
          <Tooltip contentStyle={TOOLTIP_STYLE} formatter={value => Number(value).toFixed(3)} />
          <Legend wrapperStyle={{ fontSize: 12 }} formatter={value => <span className="text-foreground">{value}</span>} />
          <ReferenceLine x={data.fund.dates[split]} stroke="hsl(var(--muted-foreground))" strokeDasharray="5 4" label={{ value: L("未见过", "Unseen"), position: "insideTopRight", fontSize: 11, fill: "hsl(var(--muted-foreground))" }} />
          <Line name={L("经理分配", "Desk chooses")} dataKey="desk" stroke="var(--pod-desk)" strokeWidth={2} dot={false} isAnimationActive={false} />
          <Line name={L("平均分配", "Equal split")} dataKey="equal" stroke="var(--pod-equal)" strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart></ResponsiveContainer></div>
      </section>
    </div>
    <CrossingPanel data={data} L={L} />
  </div>
}
