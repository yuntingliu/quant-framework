import { useState } from "react"
import { Button } from "@/components/ui/button"
import { addToScore, leaderAfterOneYear, sparkline, type PodShopEvidence, type Score } from "@/lib/podShop"
import { percent, signed, type Translate } from "./format"

const WIDTH = 220, HEIGHT = 84

export function SkillGame({ data, L }: { data: PodShopEvidence; L: Translate }) {
  const [index, setIndex] = useState(0)
  const [picked, setPicked] = useState<string | null>(null)
  const [score, setScore] = useState<Score>({ played: 0, you: 0, leader: 0 })
  const round = data.game[index], open = picked !== null
  const points = round.first_year_points, total = round.dates.length
  const shown = round.pods.map(pod => open ? pod.path : pod.path.slice(0, points))
  const low = Math.min(...shown.flat()), high = Math.max(...shown.flat())
  const leader = leaderAfterOneYear(round), skilledCount = round.pods.filter(pod => pod.skilled).length
  const choice = round.pods.find(pod => pod.name === picked)
  function pick(name: string) { if (open) return; setPicked(name); setScore(value => addToScore(value, round, name)) }
  function next() { setPicked(null); setIndex(value => (value + 1) % data.game.length) }
  const y = (value: number) => HEIGHT - ((value - low) / (high - low || 1)) * HEIGHT
  return <section className="space-y-4 rounded-lg border border-border bg-card p-4">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h3 className="text-sm font-semibold">{L("哪个团队真有本事？", "Which pod has real skill?")}</h3>
        <p className="mt-1 max-w-prose text-xs text-muted-foreground">{L(
          `这 ${round.pods.length} 个是我们制造的假团队，用真实股价交易。其中 ${skilledCount} 个有真本事，其余全靠运气。以下是它们第一年相对市场的表现，请选一个投资。`,
          `These ${round.pods.length} fake pods trade real prices. ${skilledCount} have real skill, and the rest are pure luck. This is their first year against the market. Pick one to fund.`)}</p></div>
      <p className="text-right text-xs text-muted-foreground">{L("第", "Round")} {round.round} / {data.game.length}{score.played > 0 && <><br />{L("你", "You")} {score.you}/{score.played} · {L("只选第一名", "Always picking the leader")} {score.leader}/{score.played}</>}</p>
    </div>
    <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">{round.pods.map((pod, p) => {
      const width = WIDTH, first = open ? WIDTH * (points - 1) / (total - 1) : WIDTH
      return <button key={pod.name} type="button" disabled={open} onClick={() => pick(pod.name)}
        className={`pod-card rounded-md border p-3 text-left transition-colors ${open ? "" : "hover:border-primary"} ${picked === pod.name ? "border-primary" : "border-border"}`}>
        <span className="flex items-baseline justify-between gap-2 text-xs"><span className="font-medium">{pod.name}</span><span className="font-mono tabular-nums">{signed((shown[p].at(-1)! - 1) * 100, 0)}%</span></span>
        <svg viewBox={`0 -2 ${width} ${HEIGHT + 4}`} className="mt-2 h-20 w-full" preserveAspectRatio="none" aria-hidden="true">
          <line x1={0} x2={width} y1={y(1)} y2={y(1)} stroke="hsl(var(--border))" vectorEffect="non-scaling-stroke" />
          {open && <line x1={first} x2={first} y1={0} y2={HEIGHT} stroke="hsl(var(--muted-foreground))" strokeDasharray="3 3" vectorEffect="non-scaling-stroke" />}
          <polyline fill="none" stroke={open && !pod.skilled ? "hsl(var(--muted-foreground))" : "var(--pod-desk)"} strokeWidth="2" vectorEffect="non-scaling-stroke" points={sparkline(shown[p], width, HEIGHT, low, high)} />
        </svg>
        <span className="mt-1 block min-h-8 text-xs">{open ? <><strong>{pod.skilled ? L("真本事", "Real skill") : L("运气", "Luck")}</strong><span className="text-muted-foreground"> · {L("经理给了", "desk gave")} {percent(pod.desk_share, 0)}</span></> : null}</span>
      </button>
    })}</div>
    <div className="flex min-h-9 flex-wrap items-center gap-3" aria-live="polite">{open && choice ? <>
      <p className="text-sm">{choice.skilled ? L("你选中了真本事。", "You found real skill.") : L("你选中的是运气。", "You funded luck.")} {leader !== choice.name && (round.pods.find(pod => pod.name === leader)!.skilled
        ? L(`第一年的冠军 ${leader} 有真本事。`, `The first-year leader, ${leader}, had real skill.`) : L(`第一年的冠军 ${leader} 只是运气。`, `The first-year leader, ${leader}, was only lucky.`))}</p>
      <Button size="sm" onClick={next}>{L("下一轮", "Next round")}</Button></> : null}</div>
  </section>
}
