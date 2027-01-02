import { CheckCircle2, XCircle } from "lucide-react"
import type { PodShopEvidence, Period } from "@/lib/podShop"
import { percent, podName, signed, type Translate } from "./format"

function Finding({ good, title, children }: { good: boolean; title: string; children: React.ReactNode }) {
  const Icon = good ? CheckCircle2 : XCircle
  return <article className="rounded-lg border border-border bg-card p-4"><h3 className="flex items-center gap-2 text-sm font-semibold"><Icon className={`h-4 w-4 shrink-0 ${good ? "text-emerald-700 dark:text-emerald-300" : "text-red-700 dark:text-red-300"}`} />{title}</h3><p className="mt-2 max-w-prose text-xs leading-relaxed">{children}</p></article>
}

export function Verdict({ data, L }: { data: PodShopEvidence; L: Translate }) {
  const { seen, unseen } = data.periods, bet = data.explore.hidden_bet
  const rows: Array<[string, string]> = [["desk", L("经理按规则分配", "Desk chooses by rule")], ["equal", L("平均分配", "Equal split")], ["separate", L("平均分配，无内部撮合", "Equal split, no crossing")], ["chase", L("追逐去年冠军", "Chase last year's winners")], ["calm", L("按波动分配", "Same risk for every pod")]]
  const chase = unseen.versus_equal.chase
  const favourites = bet.favourites.map(id => podName(data.pods.find(pod => pod.id === id) ?? { name: id }, L)).join(L("、", ", "))
  const years = [...new Set(data.lab.break_even.map(item => item.years))], skills = [...new Set(data.lab.break_even.map(item => item.skill))]
  const cell = (year: number, skill: number) => data.lab.break_even.find(item => item.years === year && item.skill === skill)!
  const head = "px-2 py-1.5 text-right font-normal text-muted-foreground"
  return <div className="space-y-4">
    <div className="grid gap-4 md:grid-cols-2">
      <Finding good title={L("共用交易账簿有效", "Sharing one trading book works")}>{L(
        `在未见过的数据上，每年节省 ${percent(unseen.crossing.versus_separate.gain, 2)}（95% 区间 ${percent(unseen.crossing.versus_separate.low, 2)} 至 ${percent(unseen.crossing.versus_separate.high, 2)}）。`,
        `On unseen data it added ${percent(unseen.crossing.versus_separate.gain, 2)} a year (95% range ${percent(unseen.crossing.versus_separate.low, 2)} to ${percent(unseen.crossing.versus_separate.high, 2)}).`)}</Finding>
      <Finding good={false} title={L("经理的选择失败了", "The desk's choices failed")}>{L(
        `经理每年比平均分配差 ${percent(-unseen.versus_equal.desk.gain)}。它把 ${percent(bet.favourites_share, 0)} 的资金放在 ${favourites}，而这三者其实接近同一个押注。`,
        `The desk did ${percent(-unseen.versus_equal.desk.gain)} a year worse than an equal split. It had put ${percent(bet.favourites_share, 0)} of the money into ${favourites}, which turned out to be close to one bet.`)}</Finding>
    </div>
    <p className="max-w-prose text-sm"><strong>{L("建议：", "Recommendation: ")}</strong>{L("共用一个交易账簿，资金平均分配。", "run one shared trading book and split the money equally.")} {L(
      `即使经理达到实验室里的水平，也需要约 ${Math.round(data.explore.proof.years_for_95_percent)} 年数据才能证明。`, `Even a desk as good as the one in the lab would need about ${Math.round(data.explore.proof.years_for_95_percent)} years of data to prove itself.`)}</p>
    <section className="rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("分配资金的方式", "Ways of sharing out the money")}</h3><p className="mt-1 text-xs text-muted-foreground">{L("扣除成本后的年化收益", "Return a year, after costs")}</p>
      <div className="overflow-x-auto"><table className="mt-2 w-full max-w-2xl text-right text-xs [&_td]:px-2 [&_td]:py-1.5"><thead><tr><th /><th className={head}>{seen.start.slice(0, 4)}–{seen.end.slice(0, 4)} {L("已见过", "seen")}</th><th className={head}>{unseen.start.slice(0, 4)}–{unseen.end.slice(0, 4)} {L("未见过", "unseen")}</th><th className={head}>{L("未见过期最大回撤", "Largest fall, unseen")}</th></tr></thead>
        <tbody>{rows.map(([id, label]) => <tr key={id} className="border-t border-border"><th className="px-2 py-1.5 text-left font-normal">{label}</th>{(["seen", "unseen"] as Period[]).map(name => <td key={name} className="font-mono tabular-nums">{signed(data.periods[name].funds[id].annual_return * 100)}%</td>)}<td className="font-mono tabular-nums">{percent(unseen.funds[id].max_drawdown)}</td></tr>)}
          <tr className="border-t border-border"><th className="px-2 py-1.5 text-left font-normal">{L("市场平均", "Average stock, no costs")}</th><td className="font-mono tabular-nums">{signed(seen.market.annual_return * 100)}%</td><td className="font-mono tabular-nums">{signed(unseen.market.annual_return * 100)}%</td><td className="font-mono tabular-nums">{percent(unseen.market.max_drawdown)}</td></tr></tbody></table></div>
      <p className="mt-3 max-w-prose text-xs">{L(
        `追逐去年冠军在两个时期都最好，这出乎我们意料。但在未见过的数据上，它的优势区间为 ${signed(chase.low * 100)}% 至 ${signed(chase.high * 100)}%，尚未得到证明。它值得用新数据再检验。`,
        `Chasing last year's winners did best in both periods, which we did not expect. Its lead on unseen data ranges from ${signed(chase.low * 100)}% to ${signed(chase.high * 100)}% a year, so it is not proven. It deserves a fresh test on new data.`)}</p></section>
    <section className="rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("经理何时才值得？", "When would a desk pay?")}</h3><p className="mt-1 max-w-prose text-xs text-muted-foreground">{L("模拟基金：能力持久时，经理每年比平均分配多赚多少。", "Simulated funds where skill lasts: yearly gain over an equal split.")}</p>
      <div className="overflow-x-auto"><table className="mt-2 text-right text-xs [&_td]:px-3 [&_td]:py-1.5"><thead><tr><th className={head}>{L("能力差距", "Skill gap")}</th>{years.map(year => <th key={year} className={head}>{year} {L("年", year === 1 ? "year" : "years")}</th>)}</tr></thead><tbody>{skills.map(skill => <tr key={skill} className="border-t border-border"><td className="font-mono tabular-nums">{skill.toFixed(2)}</td>{years.map(year => { const item = cell(year, skill); return <td key={year} className={`font-mono tabular-nums ${item.desk_gain > 1.96 * item.error ? "font-semibold" : "text-muted-foreground"}`}>{signed(item.desk_gain * 100)}%</td> })}</tr>)}</tbody></table></div>
      <p className="mt-2 text-xs text-muted-foreground">{L("粗体表示收益明显大于零。", "Bold means clearly above zero.")}</p></section>
    <section className="rounded-lg border border-border bg-card p-4"><h3 className="text-sm font-semibold">{L("揭晓前写下的预测", "Predictions written before opening 2025–26")}</h3>
      <ul className="mt-2 space-y-2 text-xs">{data.predictions.map(item => <li key={item.id} className="flex gap-2">{item.right ? <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-700 dark:text-emerald-300" aria-label={L("正确", "Right")} /> : <XCircle className="h-4 w-4 shrink-0 text-red-700 dark:text-red-300" aria-label={L("错误", "Wrong")} />}<span>{item.claim} <span className="text-muted-foreground">{item.observed}</span></span></li>)}</ul></section>
    <p className="max-w-prose text-xs text-muted-foreground">{data.warning}</p>
  </div>
}
