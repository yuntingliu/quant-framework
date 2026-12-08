import type { ConstraintFailure } from "@/lib/api"

/** Failure codes rendered with constraint detail instead of a plain error line. */
export const FAILURE_LABELS: Record<string, string> = {
  PORTFOLIO_CONSTRAINT_VIOLATION: "目标权重违反组合约束",
  CONSTRAINTS_INFEASIBLE: "约束互相冲突，不存在可行组合",
  SOLVER_FAILED: "优化求解失败",
  SOLUTION_VIOLATES: "求解结果未通过约束复核",
  INSUFFICIENT_HISTORY: "历史收益样本不足",
  COVARIANCE_INVALID: "协方差矩阵不可用",
  INVALID_INPUT: "优化参数无效",
  CONSTRAINT_SPEC_INVALID: "约束规则无效",
  CONSTRAINT_DATA_MISSING: "缺少约束所需资料",
  CONSTRAINT_DATA_FUTURE: "约束资料晚于决策日",
  CONSTRAINT_DATA_STALE: "约束资料已过期",
  CONSTRAINT_DATA_DUPLICATE: "约束资料存在重复记录",
  CONSTRAINT_DATA_INVALID: "约束资料不合法",
  CONSTRAINT_DATA_VERSION_INVALID: "约束资料版本不一致",
  UNCLASSIFIED_SECURITY: "持仓证券缺少行业分类",
}

/** Returns structured failure details when ``value`` is one, else ``null``. */
export function constraintFailure(value: unknown): ConstraintFailure | null {
  if (!value || typeof value !== "object") return null
  const code = (value as { code?: unknown }).code
  return typeof code === "string" && code in FAILURE_LABELS ? value as ConstraintFailure : null
}
