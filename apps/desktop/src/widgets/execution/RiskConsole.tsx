import { useCallback, useEffect, useState } from "react"
import { AlertTriangle, CheckCircle2, RefreshCw, ShieldCheck } from "lucide-react"

import {
  api,
  type PaperRebalancePreview,
  type PaperRiskAnalysis,
  type PaperRiskCompliance,
} from "../../lib/api"
import { useDataProfile } from "../../lib/data-profile"

function checkIcon(check: { passed: boolean; severity?: string }) {
  if (check.passed) return <CheckCircle2 size={16} className="ok" />
  if (check.severity === "warning") return <AlertTriangle size={16} className="warn" />
  return <AlertTriangle size={16} className="invalid" />
}

function percent(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? `${(value * 100).toFixed(2)}%` : "n/a"
}

function fixed(value: number | null | undefined, digits = 2): string {
  return typeof value === "number" && Number.isFinite(value) ? value.toFixed(digits) : "n/a"
}

function complianceLabel(value: PaperRiskCompliance): string {
  if (value.compliant) return "within the rulebook"
  if (value.paused) return "paused"
  return `${value.breaches.length} limit(s) breached`
}

export function RiskConsoleWidget() {
  const [profile] = useDataProfile()
  const [strategies, setStrategies] = useState<Array<{ id: string; name: string }>>([])
  const [strategyId, setStrategyId] = useState("sdk-v1-default")
  const [preview, setPreview] = useState<PaperRebalancePreview | null>(null)
  const [compliance, setCompliance] = useState<PaperRiskCompliance | null>(null)
  const [analysis, setAnalysis] = useState<PaperRiskAnalysis | null>(null)
  const [analysisError, setAnalysisError] = useState("")
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)
  const [analysing, setAnalysing] = useState(false)

  useEffect(() => {
    api.get<Array<{ id: string; name: string }>>("/strategy/projects")
      .then((items) => {
        setStrategies(items)
        setStrategyId((current) => (
          items.some((item) => item.id === current)
            ? current
            : items[0]?.id ?? ""
        ))
      })
      .catch((loadError: Error) => setError(loadError.message))
  }, [])

  const refresh = useCallback(async () => {
    setLoading(true)
    setError("")
    try {
      const [nextPreview, nextCompliance] = await Promise.all([
        api.post<PaperRebalancePreview>("/paper/rebalance/preview", {
          strategy_id: strategyId,
          profile,
          account_id: "paper",
        }),
        // Compliance is account-level and independent of the preview: a failure
        // here must not blank the checks that did load.
        api
          .get<PaperRiskCompliance>("/paper/risk/compliance?account_id=paper")
          .catch(() => null),
      ])
      setPreview(nextPreview)
      setCompliance(nextCompliance)
    } catch (loadError) {
      setPreview(null)
      setCompliance(null)
      setError(loadError instanceof Error ? loadError.message : String(loadError))
    } finally {
      setLoading(false)
    }
  }, [profile, strategyId])

  const analyseHoldings = useCallback(async () => {
    setAnalysing(true)
    setAnalysisError("")
    try {
      setAnalysis(await api.post<PaperRiskAnalysis>("/paper/risk/analysis", {
        account_id: "paper",
        profile,
      }))
    } catch (loadError) {
      setAnalysis(null)
      setAnalysisError(loadError instanceof Error ? loadError.message : String(loadError))
    } finally {
      setAnalysing(false)
    }
  }, [profile])

  useEffect(() => {
    if (strategyId) void refresh()
  }, [refresh, strategyId])

  const warnings = (preview?.warnings ?? []).filter((item) => item.message)
  const notes = preview?.info ?? []

  return (
    <div className="panel">
      <div className="panel-heading">
        <div>
          <h2>Risk Console</h2>
          <p>Live checks against the selected signal and current paper account.</p>
        </div>
        <ShieldCheck size={18} />
      </div>
      <div className="risk-toolbar">
        <select value={strategyId} onChange={(event) => setStrategyId(event.target.value)}>
          {strategies.map((strategy) => (
            <option key={strategy.id} value={strategy.id}>{strategy.name}</option>
          ))}
        </select>
        <span className={`research-status ${preview?.allowed ? "research_candidate" : "invalid"}`}>
          {preview?.risk_status ?? profile}
        </span>
        <button type="button" className="icon-command" title="Refresh risk checks" onClick={refresh} disabled={loading}>
          <RefreshCw aria-hidden="true" />
        </button>
      </div>
      {error && <p className="error">{error}</p>}
      {preview?.policy && (
        <div className="risk-row">
          <ShieldCheck size={16} className="ok" />
          <strong>rules in force</strong>
          <span>
            {preview.policy.label} — {preview.policy.reason}
            {preview.policy.resume_condition ? ` · ${preview.policy.resume_condition}` : ""}
          </span>
        </div>
      )}
      {preview?.metrics && (
        <div className="risk-row">
          <span />
          <strong>drawdown / last day</strong>
          <span>
            {percent(preview.metrics.drawdown)} / {percent(preview.metrics.daily_return)}
          </span>
        </div>
      )}
      {compliance && (
        <div className="risk-list">
          <div className="risk-row">
            {compliance.compliant ? (
              <CheckCircle2 size={16} className="ok" />
            ) : (
              <AlertTriangle size={16} className="invalid" />
            )}
            <strong>account compliance</strong>
            <span>{complianceLabel(compliance)}</span>
          </div>
          {compliance.transition.active && (
            <div className="risk-row">
              <AlertTriangle size={16} className="warn" />
              <strong>transition window</strong>
              <span>
                until {compliance.transition.until}: existing breaches may stay level
                or shrink, never grow
              </span>
            </div>
          )}
          {compliance.breaches.map((item) => (
            <div className="risk-row" key={`breach-${item.rule}`}>
              <AlertTriangle size={16} className="invalid" />
              <strong>{item.rule.replace(/_/g, " ")}</strong>
              <span>
                {percent(item.current)} / {percent(item.limit)}
              </span>
            </div>
          ))}
        </div>
      )}
      <div className="risk-list">
        {(preview?.checks ?? []).map((check) => (
          <div className="risk-row" key={check.name}>
            {checkIcon(check)}
            <strong>{check.name.replace(/_/g, " ")}</strong>
            <span>{check.detail}</span>
          </div>
        ))}
      </div>
      {warnings.length > 0 && (
        <div className="risk-list">
          {warnings.map((item) => (
            <div className="risk-row" key={`warning-${item.rule}-${item.symbol ?? ""}`}>
              <AlertTriangle size={16} className="warn" />
              <strong>{item.rule.replace(/_/g, " ")}</strong>
              <span>{item.message}</span>
            </div>
          ))}
        </div>
      )}
      {notes.length > 0 && (
        <div className="risk-list">
          {notes.map((item) => (
            <div className="risk-row" key={`info-${item.rule}`}>
              <span />
              <strong>research note</strong>
              <span>{item.message}</span>
            </div>
          ))}
        </div>
      )}

      <div className="panel-heading">
        <div>
          <h3>Holdings risk</h3>
          <p>Risk of the positions the account actually holds, from frozen price history.</p>
        </div>
        <button type="button" className="icon-command" title="Analyse holdings" onClick={analyseHoldings} disabled={analysing}>
          <RefreshCw aria-hidden="true" />
        </button>
      </div>
      {analysisError && <p className="error">{analysisError}</p>}
      {analysis && (
        <div>
          {analysis.portfolio?.evaluated === false && (
            <div className="risk-row">
              <AlertTriangle size={16} className="warn" />
              <strong>not evaluated</strong>
              <span>{analysis.portfolio?.note ?? "The analysis could not be evaluated."}</span>
            </div>
          )}
          <div className="risk-list">
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>annualised volatility</strong>
              <span>{percent(analysis.portfolio?.annualized_volatility)}</span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>largest position</strong>
              <span>
                {percent(analysis.concentration?.top1_weight)} ({analysis.concentration?.largest ?? "n/a"})
              </span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>effective positions</strong>
              <span>{fixed(analysis.concentration?.effective_positions)}</span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>
                value at risk ({Math.round((analysis.tail?.confidence ?? 0.95) * 100)}%)
              </strong>
              <span>{percent(analysis.tail?.value_at_risk)}</span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>expected shortfall</strong>
              <span>{percent(analysis.tail?.expected_shortfall)}</span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>diversification ratio</strong>
              <span>{fixed(analysis.portfolio?.diversification_ratio)}</span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>average correlation</strong>
              <span>{fixed(analysis.portfolio?.average_pairwise_correlation)}</span>
            </div>
            <div className="risk-row">
              {analysis.liquidity?.positions?.some((item) => item.slow) ? (
                <AlertTriangle size={16} className="warn" />
              ) : (
                <CheckCircle2 size={16} className="ok" />
              )}
              <strong>days to liquidate (slowest)</strong>
              <span>
                {fixed(analysis.liquidity?.max_days_to_liquidate, 1)} ·{" "}
                {analysis.liquidity?.slowest_symbol ?? "n/a"}
              </span>
            </div>
            {analysis.liquidity?.evaluated === false && (
              <div className="risk-row">
                <AlertTriangle size={16} className="warn" />
                <strong>liquidity not evaluated</strong>
                <span>{analysis.liquidity.note}</span>
              </div>
            )}
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>hedge: exposure needed</strong>
              <span>
                {percent(analysis.hedge?.exposure?.exposure_needed)} · cash{" "}
                {percent(analysis.hedge?.exposure?.cash_weight_needed)}
              </span>
            </div>
            <div className="risk-row">
              {analysis.hedge?.benchmark?.evaluated ? (
                <AlertTriangle size={16} className="warn" />
              ) : (
                <CheckCircle2 size={16} className="ok" />
              )}
              <strong>beta hedge notional</strong>
              <span>
                {fixed(analysis.hedge?.benchmark?.short_notional, 0)} ·{" "}
                {analysis.hedge?.benchmark?.symbol ?? "no benchmark"}
              </span>
            </div>
            <div className="risk-row">
              <CheckCircle2 size={16} className="ok" />
              <strong>residual volatility after hedge</strong>
              <span>{percent(analysis.hedge?.benchmark?.residual_annualized_volatility)}</span>
            </div>
            {analysis.hedge?.benchmark?.evaluated === false && (
              <div className="risk-row">
                <AlertTriangle size={16} className="warn" />
                <strong>hedge not evaluated</strong>
                <span>{analysis.hedge.benchmark.note}</span>
              </div>
            )}
            {analysis.tail?.evaluated === false && (
              <div className="risk-row">
                <AlertTriangle size={16} className="warn" />
                <strong>tail risk not evaluated</strong>
                <span>{analysis.tail.note}</span>
              </div>
            )}
            {(analysis.scenarios?.items ?? []).map((scenario) => (
              <div className="risk-row" key={`scenario-${scenario.start}`}>
                <AlertTriangle size={16} className="warn" />
                <strong>{scenario.start} → {scenario.end}</strong>
                <span>{percent(scenario.portfolio_return)}</span>
              </div>
            ))}
            {(analysis.warnings ?? []).map((warning) => (
              <div className="risk-row" key={`warning-${warning.slice(0, 40)}`}>
                <AlertTriangle size={16} className="warn" />
                <strong>analysis warning</strong>
                <span>{warning}</span>
              </div>
            ))}
          </div>
          {(analysis.unevaluated?.symbols ?? []).length > 0 && (
            <div className="risk-row">
              <AlertTriangle size={16} className="warn" />
              <strong>not evaluated</strong>
              <span>
                {(analysis.unevaluated?.symbols ?? []).join(", ")} (
                {percent(analysis.unevaluated?.weight_share)} of the account)
              </span>
            </div>
          )}
          <div className="risk-row">
            <span />
            <strong>inputs</strong>
            <span>{analysis.input_hash.slice(0, 12)}{analysis.cached ? " (replayed)" : ""}</span>
          </div>
          <p className="error">{analysis.disclaimer}</p>
        </div>
      )}
    </div>
  )
}
