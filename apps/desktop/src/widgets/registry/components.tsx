/**
 * Widget registry — original AlphaLab GUI IDs mapped onto barebone-safe panels.
 */
import type { ComponentType } from "react"

import { ValidationWorkbenchWidget } from "../backtest/BacktestWorkbench"
import { DataWorkbenchWidget } from "../data/DataWorkbench"
import { FactorWorkbenchWidget } from "../factors/FactorWorkbench"
import { PaperExecutionDeskWidget } from "../execution/PaperExecutionDesk"
import { RiskConsoleWidget } from "../execution/RiskConsole"
import { PodShopWidget } from "../fund/PodShop"
import { ResearchAgentPanel } from "../research/ResearchAgent"
import { ReportWorkbenchWidget } from "../research/ReportWorkbench"
import { ProjectWorkbenchWidget } from "../project/ProjectWorkbench"
import { StrategyWorkbenchWidget } from "../strategy/StrategyWorkbench"

export const widgetComponents: Record<string, ComponentType> = {
  // Parallel views over one canonical Strategy SDK v1 Python source package.
  "data.workbench": DataWorkbenchWidget,
  "project.workbench": ProjectWorkbenchWidget,
  "factor.workbench": FactorWorkbenchWidget,
  "strategy.workbench": StrategyWorkbenchWidget,
  "validation.workbench": ValidationWorkbenchWidget,
  "report.workbench": ReportWorkbenchWidget,

  // Many saved strategies run together as one research fund.
  "fund.pod-shop": PodShopWidget,

  // The Agent is hosted in the shell rail, not in the Dockview catalog.
  "research.agent": ResearchAgentPanel,

  // Paper execution remains a separate, explicit post-research flow.
  "trading.rebalance": PaperExecutionDeskWidget,
  "trading.alerts": RiskConsoleWidget,
}
