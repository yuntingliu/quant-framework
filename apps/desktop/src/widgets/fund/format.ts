export type Translate = (zh: string, en: string) => string
export const AXIS_TICK = { fontSize: 11, fill: "hsl(var(--muted-foreground))" }
export const TOOLTIP_STYLE = { fontSize: 12, background: "hsl(var(--popover))", border: "1px solid hsl(var(--border))", color: "hsl(var(--popover-foreground))" }
export const percent = (value: number, digits = 1) => `${(value * 100).toFixed(digits)}%`
export const signed = (value: number, digits = 1) => `${value >= 0 ? "+" : "−"}${Math.abs(value).toFixed(digits)}`

const ZH: Record<string, [string, string]> = {
  Momentum: ["动量", "过去六个月的赢家继续上涨。"], Reversal: ["反转", "上周跌得多的股票会反弹。"],
  "Low volatility": ["低波动", "平稳的股票胜过刺激的股票。"], "Quiet stocks": ["冷门股", "交易少的股票会补偿麻烦。"],
  Trend: ["趋势", "高于60日均线的股票继续上涨。"], Value: ["价值", "相对净资产便宜。"],
  "Earnings yield": ["盈利收益率", "相对利润便宜。"], Quality: ["质量", "股东资金的回报高。"],
  Growth: ["成长", "利润增长最快。"], "Fat margins": ["高毛利", "每笔销售留下的利润最多。"],
}
export const podName = (pod: { name: string }, L: Translate) => L(ZH[pod.name]?.[0] ?? pod.name, pod.name)
export const podIdea = (pod: { name: string; idea: string }, L: Translate) => L(ZH[pod.name]?.[1] ?? pod.idea, pod.idea)
