import { useState } from "react"
import { useMutation, useQuery } from "@tanstack/react-query"
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"
import { AlertTriangle, CheckCircle2, Info, Loader2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { COPY_LIMIT, MAXIMUM, isFinished, pairOf, problem, toggle, type Finding, type FundChoice, type FundChoices, type MyFund as Fund } from "@/lib/myFund"
import { fetchChoices, fetchFundRun, startFund } from "@/lib/myFundApi"
import { AXIS_TICK, TOOLTIP_STYLE, percent, podIdea, podName, signed, type Translate } from "./format"

const label = (name: string, L: Translate) => podName({ name }, L)

function wording(item: Finding, L: Translate): { tone: "good" | "warn" | "info"; title: string; text: string } {
  switch (item.kind) {
    case "copies": return { tone: "warn", title: L("有些策略几乎一样", "Some of these are near copies"), text: L(
      `${item.pairs.map(pair => `${label(pair.first, L)}和${label(pair.second, L)}`).join("、")}的走势高度一致。同时持有它们，分散效果很小。`,
      `${item.pairs.map(pair => `${label(pair.first, L)} and ${label(pair.second, L)}`).join("; ")} move together. Holding both spreads your risk very little.`) }
    case "few_bets": return { tone: "warn", title: L("真正独立的押注很少", "You have few separate bets"), text: L(
      `${item.count} 个策略的风险相当于 ${item.bets.toFixed(1)} 个独立押注。`, `These ${item.count} strategies carry the risk of about ${item.bets.toFixed(1)} separate ones.`) }
    case "enough_bets": return { tone: "good", title: L("整体风险足够分散", "Overall, the risk is well spread"), text: L(
      `${item.count} 个策略的风险相当于 ${item.bets.toFixed(1)} 个独立押注。`, `These ${item.count} strategies carry the risk of about ${item.bets.toFixed(1)} separate ones.`) }
    case "crossing": return { tone: "good", title: L("共用账簿节省了成本", "Sharing one book saves money"), text: L(
      `内部撮合减少了 ${percent(item.trading_avoided)} 的交易，每年节省约 ${percent(item.saved_per_year, 2)}。`, `Swapping opposite orders inside the fund avoids ${percent(item.trading_avoided)} of trading and saves about ${percent(item.saved_per_year, 2)} a year.`) }
    case "no_crossing": return { tone: "info", title: L("共用账簿几乎不省钱", "Sharing one book saves almost nothing"), text: L(
      "这些策略很少在同一天反向交易同一股票。", "These strategies rarely trade the same stock in opposite directions on the same day.") }
    case "too_short": return { tone: "info", title: L("时间太短，经理无法判断", "Too short for the desk to judge"), text: L(
      "经理需要约半年的记录，因此资金保持平均分配。", "It needs about half a year of results, so the money stayed split equally.") }
    case "two_only": return { tone: "info", title: L("两个策略时，经理没有选择余地", "With two strategies the desk has nothing to choose"), text: L(
      "每个策略最多获得 40%，所以两个策略总是平分。", "No strategy may hold more than 40%, so two always split the money equally.") }
    default: {
      const range = L(`（95% 区间 ${signed(item.low * 100)}% 至 ${signed(item.high * 100)}%）`, ` (95% range ${signed(item.low * 100)}% to ${signed(item.high * 100)}%)`)
      const gap = L(`经理与平均分配相比，每年相差 ${signed(item.gain * 100)}%${range}。`, `The desk's gain over an equal split was ${signed(item.gain * 100)}% a year${range}. `)
      if (item.kind === "desk_better") return { tone: "info", title: L("经理在这段历史中更好", "The desk did better in this period"), text: gap + L("在我们的未见数据测试中，同样的经理失败了，所以平均分配仍是更稳妥的选择。", "The same desk failed our test on unseen data, so an equal split is still the safer choice.") }
      return { tone: item.kind === "desk_worse" ? "warn" : "info", title: item.kind === "desk_worse" ? L("经理的选择更差", "The desk's choices did worse") : L("经理没有证明自己更好", "The desk did not prove itself"), text: gap + L("请使用平均分配。", "Use an equal split.") }
    }
  }
}

function Findings({ items, L }: { items: Finding[]; L: Translate }) {
  return <ul className="grid gap-3 md:grid-cols-2">{items.map(item => {
    const { tone, title, text } = wording(item, L), Icon = tone === "good" ? CheckCircle2 : tone === "warn" ? AlertTriangle : Info
    const color = tone === "good" ? "text-emerald-700 dark:text-emerald-300" : tone === "warn" ? "text-amber-800 dark:text-amber-300" : "text-muted-foreground"
    return <li key={item.kind} className="rounded-lg border border-border bg-card p-4"><h3 className="flex items-center gap-2 text-sm font-semibold"><Icon className={`h-4 w-4 shrink-0 ${color}`} />{title}</h3><p className="mt-1.5 max-w-prose text-xs leading-relaxed">{text}</p></li>
  })}</ul>
}

function Overlap({ fund, L }: { fund: Fund; L: Translate }) {
  const names = fund.strategies.map(item => item.name)
  return <section className="min-w-0 rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("它们有多相似？", "How alike are they?")}</h3>
    <p className="mt-1 max-w-prose text-xs text-muted-foreground">{L(`1 表示走势完全相同，0 表示无关。达到 ${COPY_LIMIT} 视为复制品。括号内是相同持股的比例。`, `1 means they move as one, 0 means unrelated. From ${COPY_LIMIT} they count as copies. The share of money in the same stocks is in brackets.`)}</p>
    <div className="overflow-x-auto"><table className="mt-3 text-xs [&_td]:min-w-20 [&_td]:px-2 [&_td]:py-1.5 [&_td]:text-center [&_th]:px-2 [&_th]:py-1.5">
      <thead><tr><th />{names.slice(0, -1).map(name => <th key={name} className="max-w-28 text-center align-bottom font-normal text-muted-foreground">{label(name, L)}</th>)}</tr></thead>
      <tbody>{names.slice(1).map((row, r) => <tr key={row}><th className="max-w-44 text-left font-normal">{label(row, L)}</th>
        {names.slice(0, -1).map((column, c) => {
          const pair = c <= r ? pairOf(fund.pairs, row, column) : undefined
          if (!pair) return <td key={column} />
          return <td key={column} className={`whitespace-nowrap border border-card font-mono tabular-nums ${pair.correlation >= COPY_LIMIT ? "font-semibold" : ""}`} style={{ background: `hsl(var(--chart-1) / ${(Math.max(0, pair.correlation) * 0.35).toFixed(3)})` }}>{pair.correlation.toFixed(2).replace("-", "−")} <span className="font-normal">({percent(pair.common_holdings, 0)})</span></td>
        })}</tr>)}</tbody></table></div></section>
}

function Results({ fund, L }: { fund: Fund; L: Translate }) {
  const number = "px-2 py-1.5 text-right font-mono tabular-nums", head = "px-2 py-1.5 text-right font-normal text-muted-foreground"
  const chart = fund.paths.dates.map((date, i) => ({ date, equal: fund.paths.equal[i], desk: fund.paths.desk[i], market: fund.paths.market[i] }))
  const rows: Array<[string, Fund["market"], boolean]> = [
    [L("基金：平均分配", "Fund, equal split"), fund.funds.equal, true], [L("基金：经理分配", "Fund, desk chooses"), fund.funds.desk, true],
    [L("分开运行，不撮合", "Run apart, no swapping"), fund.funds.separate, false],
    ...fund.strategies.map(item => [label(item.name, L), item, false] as [string, Fund["market"], boolean])]
  return <div className="space-y-4" data-testid="my-fund-results">
    <Findings items={fund.findings} L={L} />
    <div className="grid gap-4 xl:grid-cols-2">
      <section className="min-w-0 rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("1 元变成多少", "What 1 yuan became")}</h3>
        <div className="mt-3 h-72"><ResponsiveContainer width="100%" height="100%"><LineChart data={chart} margin={{ top: 8, right: 12, bottom: 4, left: 0 }}>
          <CartesianGrid stroke="hsl(var(--border))" vertical={false} />
          <XAxis dataKey="date" tick={AXIS_TICK} minTickGap={52} tickFormatter={value => String(value).slice(0, 7)} />
          <YAxis domain={["auto", "auto"]} tick={AXIS_TICK} width={40} tickFormatter={value => Number(value).toFixed(2)} />
          <Tooltip contentStyle={TOOLTIP_STYLE} formatter={value => Number(value).toFixed(3)} />
          <Legend wrapperStyle={{ fontSize: 12 }} formatter={value => <span className="text-foreground">{value}</span>} />
          <Line name={L("市场平均", "Average stock")} dataKey="market" stroke="hsl(var(--muted-foreground))" strokeDasharray="4 3" strokeWidth={2} dot={false} isAnimationActive={false} />
          <Line name={L("经理分配", "Desk chooses")} dataKey="desk" stroke="var(--pod-desk)" strokeWidth={2} dot={false} isAnimationActive={false} />
          <Line name={L("平均分配", "Equal split")} dataKey="equal" stroke="var(--pod-equal)" strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart></ResponsiveContainer></div></section>
      <Overlap fund={fund} L={L} />
    </div>
    <section className="min-w-0 rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("扣除成本后的结果", "Results after costs")}</h3>
      <p className="mt-1 text-xs text-muted-foreground">{fund.start} – {fund.end}</p>
      <div className="overflow-x-auto"><table className="mt-2 w-full min-w-[560px] text-xs"><thead><tr><th /><th className={head}>{L("年化收益", "Return a year")}</th><th className={head}>{L("相对市场", "Against the market")}</th><th className={head}>{L("波动", "Yearly swing")}</th><th className={head}>{L("最大回撤", "Largest fall")}</th></tr></thead>
        <tbody>{rows.map(([name, item, strong], i) => <tr key={`${i}-${name}`} className="border-t border-border"><th className={`px-2 py-1.5 text-left ${strong ? "font-semibold" : "font-normal"}`}>{name}</th><td className={number}>{signed(item.annual_return * 100)}%</td><td className={number}>{signed((item.annual_return - fund.market.annual_return) * 100)}%</td><td className={number}>{percent(item.volatility)}</td><td className={number}>{percent(item.max_drawdown)}</td></tr>)}
          <tr className="border-t border-border"><th className="px-2 py-1.5 text-left font-normal">{L("市场平均，无成本", "Average stock, no costs")}</th><td className={number}>{signed(fund.market.annual_return * 100)}%</td><td className={number}>—</td><td className={number}>{percent(fund.market.volatility)}</td><td className={number}>{percent(fund.market.max_drawdown)}</td></tr></tbody></table></div></section>
    <p className="max-w-prose text-xs text-muted-foreground">{L("这是示例数据上的历史结果，不代表未来。不要只因为某个组合在这里获胜就选择它。", "These are past results on the sample data and do not show what happens next. Do not pick a mix just because it won here.")}</p>
  </div>
}

function Choice({ item, on, full, onToggle, L }: { item: FundChoice; on: boolean; full: boolean; onToggle: () => void; L: Translate }) {
  const id = `fund-${item.id}`
  return <div className="flex items-start gap-2 rounded-md border border-border p-2.5">
    <Checkbox id={id} checked={on} disabled={full && !on} onCheckedChange={onToggle} className="mt-0.5" />
    <label htmlFor={id} className="min-w-0 cursor-pointer text-xs"><span className="block font-medium">{label(item.name, L)}</span>
      <span className="line-clamp-2 text-muted-foreground">{podIdea({ name: item.name, idea: item.description }, L)}</span></label></div>
}

function Builder({ choices, L }: { choices: FundChoices; L: Translate }) {
  const [chosen, setChosen] = useState<string[]>([])
  const [start, setStart] = useState(choices.start), [end, setEnd] = useState(choices.end)
  const build = useMutation({ mutationFn: () => startFund(chosen, start, end) })
  const poll = useQuery({
    queryKey: ["my-fund", build.data?.id], queryFn: () => fetchFundRun(build.data!.id), enabled: Boolean(build.data),
    refetchInterval: query => isFinished(query.state.data) || query.state.error ? false : 700, retry: 2, staleTime: Infinity,
  })
  const run = poll.data ?? build.data, busy = build.isPending || (Boolean(run) && !isFinished(run) && !poll.error)
  const blocked = problem(chosen, start, end, choices), full = chosen.length >= MAXIMUM
  const failure = build.error?.message ?? poll.error?.message ?? run?.error
  const group = (title: string, ready: boolean, hint?: string) => {
    const items = choices.strategies.filter(item => item.ready_made === ready)
    return <fieldset disabled={busy}><legend className="text-xs font-semibold">{title}</legend>{hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      <div className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-5">{items.map(item => <Choice key={item.id} item={item} on={chosen.includes(item.id)} full={full} onToggle={() => setChosen(value => toggle(value, item.id))} L={L} />)}</div></fieldset>
  }
  return <div className="space-y-4">
    <section className="space-y-4 rounded-lg border border-border bg-card p-4">
      <div><h3 className="text-sm font-semibold">{L("选择 2 到 10 个策略", "Pick 2 to 10 strategies")}</h3>
        <p className="mt-1 max-w-prose text-xs text-muted-foreground">{L("把您保存的策略当作一只基金运行，看看哪些重复，以及合在一起是否更省钱。", "Run your saved strategies as one fund. You will see which ones repeat each other and whether they are cheaper to run together.")}</p></div>
      {group(L("您的策略", "Your strategies"), false, L("在“项目”中保存的策略会显示在这里。", "Anything you save under Projects appears here."))}
      {group(L("现成团队", "Ready-made pods"), true)}
      <div className="flex flex-wrap items-end gap-3">
        <label className="text-xs">{L("开始", "From")}<Input type="date" className="mt-1 w-40" disabled={busy} value={start} min={choices.start} max={choices.end} onChange={event => setStart(event.target.value)} /></label>
        <label className="text-xs">{L("结束", "To")}<Input type="date" className="mt-1 w-40" disabled={busy} value={end} min={choices.start} max={choices.end} onChange={event => setEnd(event.target.value)} /></label>
        <Button disabled={busy || blocked !== null} onClick={() => build.mutate()}>{busy && <Loader2 className="animate-spin" />}{L("作为一只基金运行", "Run as one fund")}</Button>
        <p className="min-h-4 text-xs text-muted-foreground" role="status">{busy ? L(`已完成 ${run?.done ?? 0} / ${run?.total ?? chosen.length} 个策略`, `${run?.done ?? 0} of ${run?.total ?? chosen.length} strategies done`)
          : blocked === "too_few" ? L("至少选择两个。", "Pick at least two.") : blocked === "dates" ? L(`日期须在 ${choices.start} 至 ${choices.end} 之间。`, `Use dates from ${choices.start} to ${choices.end}.`)
          : L("这会运行所选策略的代码。您自己的策略每个约需半分钟。", "This runs the chosen strategies' code. Each of your own can take about half a minute.")}</p></div>
      {failure && !busy && <p role="alert" className="flex items-start gap-2 text-xs text-destructive"><AlertTriangle className="h-4 w-4 shrink-0" />{failure}</p>}
    </section>
    {run?.result && <Results fund={run.result} L={L} />}
  </div>
}

export function MyFund({ L }: { L: Translate }) {
  const query = useQuery({ queryKey: ["fund-choices"], queryFn: fetchChoices })
  if (query.error) return <p role="alert" className="text-xs text-destructive">{query.error.message} <Button size="sm" variant="outline" onClick={() => void query.refetch()}>{L("重试", "Try again")}</Button></p>
  return query.data ? <Builder choices={query.data} L={L} /> : <p className="text-xs text-muted-foreground">{L("正在加载策略…", "Loading strategies…")}</p>
}
