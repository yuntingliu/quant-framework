import { apiPost } from "./api"
import type { PodShopEvidence } from "./podShop"

/** The agent reads the same tool, so the screen and the agent cannot disagree. */
export async function fetchPodShop(): Promise<PodShopEvidence> {
  return (await apiPost<{ result: PodShopEvidence }>("/agent/data-tools/fund.evidence/invoke", { input: {} })).result
}
