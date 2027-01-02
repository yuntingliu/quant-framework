/** Types and pure calculations for the Pod Shop screen. No browser or network code here. */

export type Period = "seen" | "unseen"
export type PodStatus = "active" | "warned" | "benched" | "waiting"
export interface Performance { annual_return: number; volatility: number; max_drawdown: number; active_return: number; active_volatility: number; skill: number }
export interface Interval { gain: number; low: number; high: number }
export interface MeetingPod { pod: string; share: number; measured_skill: number; doubted_skill: number; seat_size: number; drawdown: number; status: PodStatus }
export interface Meeting { date: string; real_bets: number | null; pods: MeetingPod[] }
export interface GameRound {
  round: number; dates: string[]; first_year_points: number; desk_gain: number
  pods: Array<{ name: string; path: number[]; skilled: boolean; desk_share: number }>
}
export interface CrossedStock { stock: string; orders: Record<string, number>; crossed: number; sent: number }
export interface PeriodResult {
  start: string; end: string; funds: Record<string, Performance>; market: Performance
  versus_equal: Record<string, Interval>
  crossing: { trading_avoided: number; saved_per_year: number; versus_separate: Interval }
}
export interface PodShopEvidence {
  warning: string; frozen_at: string; split: string
  predictions: Array<{ id: string; claim: string; right: boolean; observed: string }>
  pods: Array<{ id: string; name: string; idea: string; seen: Performance; unseen: Performance }>
  periods: Record<Period, PeriodResult>
  fund: {
    dates: string[]; equity: Record<string, number[]>; market: number[]
    pod_paths: Record<string, number[]>; desk_money: Record<string, number[]>; meetings: Meeting[]
  }
  crossing_example: { date: string; wanted: number; sent: number; stocks: CrossedStock[] }
  simulated: { variants: Record<string, { gain: number }> }
  lab: {
    levels: Record<string, { funds: number; best_after_one_year_is_skilled: number; desk_gain: number; desk_beats_equal: number }>
    break_even: Array<{ years: number; skill: number; desk_gain: number; error: number }>
  }
  explore: {
    hidden_bet: { favourites: string[]; favourites_share: number; link_between_favourites: { before: number; after: number } }
    proof: { years_for_95_percent: number }
  }
  game: GameRound[]
}

export const BET_ALARM = 3

/** The last desk meeting held on or before a day. Money moves the next session. */
export function meetingAt(meetings: Meeting[], day: string): Meeting | null {
  let found: Meeting | null = null
  for (const meeting of meetings) {
    if (meeting.date > day) break
    found = meeting
  }
  return found
}

export function betAlarm(meeting: Meeting | null): boolean {
  return meeting?.real_bets != null && meeting.real_bets < BET_ALARM
}

export function leaderAfterOneYear(round: GameRound): string {
  const last = round.first_year_points - 1
  return round.pods.reduce((best, pod) => pod.path[last] > best.path[last] ? pod : best).name
}

export interface Score { played: number; you: number; leader: number }

export function addToScore(score: Score, round: GameRound, picked: string): Score {
  const skilled = (name: string) => Number(round.pods.find(pod => pod.name === name)?.skilled ?? false)
  return { played: score.played + 1, you: score.you + skilled(picked), leader: score.leader + skilled(leaderAfterOneYear(round)) }
}

/** SVG points for a small line chart, scaled to its own range. */
export function sparkline(values: number[], width: number, height: number, low: number, high: number): string {
  const span = high - low || 1
  const step = values.length > 1 ? width / (values.length - 1) : 0
  return values.map((value, i) => `${(i * step).toFixed(1)},${(height - ((value - low) / span) * height).toFixed(1)}`).join(" ")
}
