import type { Interval, Performance } from "./podShop"

export const MINIMUM = 2, MAXIMUM = 10, COPY_LIMIT = 0.7

export interface FundChoice { id: string; name: string; description: string; ready_made: boolean }
export interface FundChoices { strategies: FundChoice[]; start: string; end: string }
export interface Pair { first: string; second: string; correlation: number; common_holdings: number }
export type Finding =
  | { kind: "copies"; pairs: Pair[] }
  | { kind: "few_bets" | "enough_bets"; bets: number; count: number }
  | { kind: "crossing" | "no_crossing"; trading_avoided: number; saved_per_year: number }
  | { kind: "too_short" | "two_only" }
  | ({ kind: "desk_better" | "desk_worse" | "desk_unproven" } & Interval)
export interface MyFund {
  start: string; end: string; separate_bets: number; pairs: Pair[]; findings: Finding[]; note: string
  strategies: Array<Performance & { id: string; name: string; ready_made: boolean; decisions: number; desk_share: number }>
  funds: Record<"equal" | "desk" | "separate", Performance>
  market: Performance
  paths: { dates: string[] } & Record<"equal" | "desk" | "separate" | "market", number[]>
}
export interface FundRun {
  id: string; status: "queued" | "running" | "succeeded" | "failed"
  done: number; total: number; error: string | null; result: MyFund | null
}

export const isFinished = (run: FundRun | null | undefined) => run?.status === "succeeded" || run?.status === "failed"

/** Tick or untick one strategy. A full fund takes no more. */
export function toggle(chosen: string[], id: string): string[] {
  if (chosen.includes(id)) return chosen.filter(item => item !== id)
  return chosen.length < MAXIMUM ? [...chosen, id] : chosen
}

/** Why the fund cannot be built yet, or null when it can. */
export function problem(chosen: string[], start: string, end: string, limits: FundChoices): "too_few" | "dates" | null {
  if (chosen.length < MINIMUM) return "too_few"
  return start && end && start < end && start >= limits.start && end <= limits.end ? null : "dates"
}

export function pairOf(pairs: Pair[], a: string, b: string): Pair | undefined {
  return pairs.find(pair => (pair.first === a && pair.second === b) || (pair.first === b && pair.second === a))
}
