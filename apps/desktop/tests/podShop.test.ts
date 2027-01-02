import assert from "node:assert/strict"
import { describe, it } from "node:test"
import { addToScore, betAlarm, leaderAfterOneYear, meetingAt, sparkline, type GameRound, type Meeting } from "../src/lib/podShop.ts"

const meetings: Meeting[] = [
  { date: "2024-01-26", real_bets: 4.4, pods: [] },
  { date: "2024-12-27", real_bets: 2.9, pods: [] },
]
const round: GameRound = {
  round: 1, dates: ["a", "b", "c", "d"], first_year_points: 2, desk_gain: 0,
  pods: [
    { name: "Lucky", path: [1, 1.3, 0.9, 0.8], skilled: false, desk_share: 0.4 },
    { name: "Skilled", path: [1, 1.1, 1.3, 1.5], skilled: true, desk_share: 0.2 },
  ],
}

describe("pod shop screen", () => {
  it("never shows a desk meeting before it happened", () => {
    assert.equal(meetingAt(meetings, "2024-01-25"), null)
    assert.equal(meetingAt(meetings, "2024-12-26")?.date, "2024-01-26")
    assert.equal(meetingAt(meetings, "2024-12-27")?.date, "2024-12-27")
  })
  it("raises the alarm only when few separate bets remain", () => {
    assert.equal(betAlarm(null), false)
    assert.equal(betAlarm(meetings[0]), false)
    assert.equal(betAlarm(meetings[1]), true)
  })
  it("judges the leader on the first year alone and keeps both scores", () => {
    assert.equal(leaderAfterOneYear(round), "Lucky")
    const start = { played: 0, you: 0, leader: 0 }
    assert.deepEqual(addToScore(start, round, "Skilled"), { played: 1, you: 1, leader: 0 })
    assert.deepEqual(addToScore(start, round, "Lucky"), { played: 1, you: 0, leader: 0 })
  })
  it("scales lines safely", () => {
    assert.equal(sparkline([1, 2], 10, 10, 1, 2), "0.0,10.0 10.0,0.0")
    assert.equal(sparkline([1], 10, 10, 1, 1), "0.0,10.0")
  })
})
