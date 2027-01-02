import { apiGet, apiPost } from "./api"
import type { FundChoices, FundRun } from "./myFund"

export const fetchChoices = () => apiGet<FundChoices>("/fund/strategies")
/** Called only from the button that says it runs the strategies' code. */
export const startFund = (strategy_ids: string[], start: string, end: string) =>
  apiPost<FundRun>("/fund/runs", { strategy_ids, start, end, confirm_python_execution: true })
export const fetchFundRun = (id: string) => apiGet<FundRun>(`/fund/runs/${encodeURIComponent(id)}`)
