"""Core-owned verification of portfolio target weights against declared rules."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import Any, Mapping, Sequence

import pandas as pd

from alphalab.sdk.v1.constraint_math import (
    CovarianceByModel,
    evaluate_constraints,
    holds_no_risky_securities,
    is_no_risk_check,
)
from alphalab.sdk.v1.constraints import (
    BenchmarkDeviationConstraint,
    ConstraintCheck,
    PortfolioConstraintData,
    PortfolioConstraintError,
    PortfolioConstraintSet,
    RiskBudgetConstraint,
    RiskModelEstimate,
    RiskModelSpec,
    binding_checks,
    constraint_check_record,
    constraint_data_from_frames,
    estimate_risk_models,
    returns_from_bars,
    unclassified_symbols,
)
from alphalab.sdk.v1.model import PortfolioDecision

# Share of the 64 KB bound given to the checks inside one evidence record.
EVIDENCE_CHECK_RECORD_BYTES = 48_000


class PortfolioConstraintViolation(ValueError):
    """A target whose independently recomputed checks do not all pass."""

    def __init__(self, checks: tuple[ConstraintCheck, ...]) -> None:
        self.checks = checks
        # The evidence record of the failed check (data version, risk-model
        # windows), when the caller built one; see planned_constraint_evidence.
        self.evidence: dict[str, Any] | None = None
        failures = [
            f"{check.layer}/{check.constraint_id}/{check.subject}: {check.status} "
            f"(actual={check.actual}, lower={check.lower}, upper={check.upper})"
            for check in checks
            if check.status != "pass"
        ]
        super().__init__("portfolio constraints failed: " + "; ".join(failures))

    def to_dict(self) -> dict[str, Any]:
        """Structured, JSON-ready form for run records, the API, and the workbench."""

        return {
            "code": "PORTFOLIO_CONSTRAINT_VIOLATION",
            "message": str(self),
            "checks": constraint_check_record(self.checks, max_bytes=EVIDENCE_CHECK_RECORD_BYTES),
        }


def verify_portfolio_constraints(
    decision: PortfolioDecision,
    *,
    project_constraints: PortfolioConstraintSet | Mapping[str, Any] | None = None,
    constraint_data: PortfolioConstraintData | Mapping[str, Any] | None = None,
    covariance_by_model: CovarianceByModel | None = None,
    as_of: dt.date | str | pd.Timestamp | None = None,
) -> tuple[ConstraintCheck, ...]:
    """Recompute project and strategy checks using only core-supplied market data.

    A decision may name a data version for audit, but cannot supply its own
    classifications, benchmark weights, or covariance. Missing core inputs
    fail closed rather than accepting the strategy's optimizer diagnostics.
    """

    project_set = _constraint_set(project_constraints)
    layers = (("project", project_set), ("strategy", decision.constraints))
    if not any(rule_set is not None and rule_set.constraints for _, rule_set in layers):
        return ()
    if constraint_data is None:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING", "core constraint data is unavailable for target verification"
        )
    data = (
        PortfolioConstraintData.from_dict(constraint_data)
        if isinstance(constraint_data, Mapping)
        else constraint_data
    )
    if not isinstance(data, PortfolioConstraintData):
        raise TypeError("constraint_data must be PortfolioConstraintData")
    if as_of is not None and data.as_of != pd.Timestamp(as_of).date():
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", "core constraint data date does not match decision date"
        )
    if (
        decision.constraint_data_version is not None
        and decision.constraint_data_version != data.data_version
    ):
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_VERSION_INVALID",
            "decision data version does not match independently loaded core data",
        )
    checks = tuple(
        check
        for layer, rule_set in layers
        if rule_set is not None and rule_set.constraints
        for check in evaluate_constraints(
            rule_set,
            data,
            decision.target_weights,
            layer=layer,
            stage="target",
            covariance_by_model=covariance_by_model,
        )
    )
    evaluated = {(check.layer, check.constraint_id) for check in checks}
    cash_only = holds_no_risky_securities(decision.target_weights)
    for layer, rule_set in layers:
        if rule_set is not None:
            for constraint in rule_set.constraints:
                if cash_only and isinstance(constraint, RiskBudgetConstraint):
                    # A cash-only target has no risk to budget, and a
                    # security-level budget has no subject to report.
                    continue
                if (layer, constraint.id) not in evaluated:
                    raise PortfolioConstraintError(
                        "CONSTRAINT_DATA_MISSING",
                        f"no target check was produced for {layer} constraint {constraint.id!r}",
                        constraint_id=constraint.id,
                    )
    if any(check.status != "pass" and not is_no_risk_check(check) for check in checks):
        raise PortfolioConstraintViolation(checks)
    return checks


def verify_planned_portfolio_constraints(
    decision: PortfolioDecision,
    planned_weights: Mapping[str, float],
    current_weights: Mapping[str, float],
    *,
    project_constraints: PortfolioConstraintSet | Mapping[str, Any] | None = None,
    constraint_data: PortfolioConstraintData | Mapping[str, Any] | None = None,
    covariance_by_model: CovarianceByModel | None = None,
    as_of: dt.date | str | pd.Timestamp | None = None,
) -> tuple[ConstraintCheck, ...]:
    """Check the executable, post-cost plan against the pre-trade book.

    A still-violated check is allowed only when it improves on the actual
    pre-trade book. Both books use the same core-owned execution-date data.
    """

    project_set = _constraint_set(project_constraints)
    layers = (("project", project_set), ("strategy", decision.constraints))
    if not any(rule_set is not None and rule_set.constraints for _, rule_set in layers):
        return ()
    if constraint_data is None:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING",
            "core constraint data is unavailable for planned verification",
        )
    data = (
        PortfolioConstraintData.from_dict(constraint_data)
        if isinstance(constraint_data, Mapping)
        else constraint_data
    )
    if not isinstance(data, PortfolioConstraintData):
        raise TypeError("constraint_data must be PortfolioConstraintData")
    if as_of is not None and data.as_of != pd.Timestamp(as_of).date():
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", "core constraint data date does not match execution date"
        )

    # Keep securities that are bought or fully exited in both evaluations.
    # An implicit per-security risk budget must see the same subject universe.
    symbols = sorted(set(current_weights) | set(planned_weights))
    before_weights = {symbol: current_weights.get(symbol, 0.0) for symbol in symbols}
    after_weights = {symbol: planned_weights.get(symbol, 0.0) for symbol in symbols}
    # Group subjects come from every security held on either side, so a sector
    # or the unclassified group that only one book holds is reported at zero
    # weight in the other, and every planned check has a pre-trade reference.
    held = sorted(
        symbol
        for symbol in symbols
        if before_weights[symbol] != 0.0 or after_weights[symbol] != 0.0
    )
    planned_cash_only = holds_no_risky_securities(after_weights)
    result: list[ConstraintCheck] = []
    for layer, rule_set in layers:
        if rule_set is None or not rule_set.constraints:
            continue
        before = evaluate_constraints(
            rule_set,
            data,
            before_weights,
            layer=layer,
            stage="planned",
            covariance_by_model=covariance_by_model,
            subject_symbols=held,
        )
        planned = evaluate_constraints(
            rule_set,
            data,
            after_weights,
            layer=layer,
            stage="planned",
            covariance_by_model=covariance_by_model,
            subject_symbols=held,
        )
        references = {(check.constraint_id, check.subject): check for check in before}
        evaluated = {(check.constraint_id, check.subject) for check in planned}
        for constraint in rule_set.constraints:
            if planned_cash_only and isinstance(constraint, RiskBudgetConstraint):
                continue
            if not any(key[0] == constraint.id for key in evaluated):
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_MISSING",
                    f"no planned check was produced for {layer} constraint {constraint.id!r}",
                    constraint_id=constraint.id,
                )
        for check in planned:
            reference = references.get((check.constraint_id, check.subject))
            if reference is None:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_MISSING",
                    f"no pre-trade check was produced for {layer}/{check.constraint_id}/{check.subject}",
                    constraint_id=check.constraint_id,
                )
            if (
                check.status == "fail"
                and reference.status == "fail"
                and check.slack is not None
                and reference.slack is not None
                and check.slack > reference.slack + check.tolerance
            ):
                check = replace(check, status="improved", reference=reference.actual)
            result.append(check)
    checks = tuple(result)
    if any(
        check.status not in {"pass", "improved"} and not is_no_risk_check(check)
        for check in checks
    ):
        raise PortfolioConstraintViolation(checks)
    return checks


def project_constraint_set(settings: Mapping[str, Any] | None) -> PortfolioConstraintSet | None:
    """The project-layer rule set frozen with the Run settings, if any."""

    value = (settings or {}).get("portfolio_constraints")
    constraint_set = _constraint_set(value)
    return constraint_set if constraint_set is not None and constraint_set.constraints else None


def constraint_requirements(
    constraint_sets: Sequence[PortfolioConstraintSet | None],
) -> dict[str, list[str]]:
    """Data a run must load for the given rule sets, in DATA_REQUIREMENTS form.

    Classifications are ``daily_factors`` fields; benchmarks are
    ``index_components`` indexes.  Returns for risk budgets come from bars,
    which every run loads.
    """

    classifications: set[str] = set()
    benchmarks: set[str] = set()
    for constraint_set in constraint_sets:
        if constraint_set is None:
            continue
        classifications.update(constraint_set.classifications)
        benchmarks.update(constraint_set.benchmarks)
    requirements: dict[str, list[str]] = {}
    if classifications:
        requirements["daily_factors"] = sorted(classifications)
    if benchmarks:
        requirements["index_components"] = sorted(benchmarks)
    return requirements


class ConstraintInputs:
    """Core-owned constraint inputs built from the frames a run has loaded.

    The strategy worker and the event engine each hold one over the same frames,
    so ``PortfolioContext.constraint_data()``, the target check, and the planned
    check all see identical data for a date.  Results are cached per date.
    """

    def __init__(
        self,
        *,
        daily_factors: pd.DataFrame | None = None,
        index_components: pd.DataFrame | None = None,
        bars: pd.DataFrame | None = None,
    ) -> None:
        self._daily_factors = daily_factors
        self._index_components = index_components
        self._bars = bars
        self._data: dict[tuple[dt.date, dt.date], PortfolioConstraintData] = {}
        self._returns: pd.DataFrame | None = None
        self._supplied_data: PortfolioConstraintData | None = None
        self._supplied_covariances: CovarianceByModel | None = None

    @classmethod
    def supplied(
        cls,
        data: PortfolioConstraintData | Mapping[str, Any],
        covariance_by_model: CovarianceByModel | None = None,
    ) -> ConstraintInputs:
        """Inputs the core already built, for example in a unit test.

        The data is used as given; its date is still checked against the
        decision or execution date by the verifier.
        """

        inputs = cls()
        inputs._supplied_data = (
            PortfolioConstraintData.from_dict(data) if isinstance(data, Mapping) else data
        )
        inputs._supplied_covariances = dict(covariance_by_model or {})
        return inputs

    def data(self, as_of: Any, returns_through: Any | None = None) -> PortfolioConstraintData:
        """Constraint data for ``as_of``; risk windows end on ``returns_through``.

        ``returns_through`` defaults to ``as_of``.  It is not part of the data
        version, so a decision at the open and one at the close of the same day
        share the snapshots and the version.
        """

        day = pd.Timestamp(as_of).date()
        through = day if returns_through is None else pd.Timestamp(returns_through).date()
        if self._supplied_data is not None:
            # A supplied snapshot for another date is returned unchanged; the
            # verifier rejects it with a date mismatch.
            if self._supplied_data.returns_through == through or through > self._supplied_data.as_of:
                return self._supplied_data
            return replace(self._supplied_data, returns_through=through)
        key = (day, through)
        if key not in self._data:
            self._data[key] = constraint_data_from_frames(
                day,
                daily_factors=self._daily_factors,
                index_components=self._index_components,
                returns_through=through,
            )
        return self._data[key]

    def risk_models(
        self,
        constraint_sets: Sequence[PortfolioConstraintSet | None],
        symbols: Sequence[str],
        as_of: Any,
    ) -> dict[RiskModelSpec, RiskModelEstimate]:
        # A cash-only book needs no covariance: its risk-budget checks are
        # NO_RISKY_HOLDINGS without one.
        if not symbols or not any(
            isinstance(constraint, RiskBudgetConstraint)
            for constraint_set in constraint_sets
            if constraint_set is not None
            for constraint in constraint_set.constraints
        ):
            return {}
        if self._supplied_covariances is not None:
            return {
                spec: RiskModelEstimate(covariance=covariance, diagnostics={"supplied": True})
                for spec, covariance in self._supplied_covariances.items()
            }
        if self._returns is None:
            bars = self._bars if self._bars is not None else pd.DataFrame()
            self._returns = returns_from_bars(bars)
        return estimate_risk_models(
            constraint_sets, self._returns, sorted(symbols), as_of=pd.Timestamp(as_of).date()
        )


def returns_known_through(as_of: Any, *, at_open: bool) -> dt.date:
    """The last date whose returns are known at a decision or execution.

    At the open the same-day close is unknown, so risk windows end on the
    previous day; at the close they include the day.  Daily returns exist only
    on sessions, so the previous calendar day selects the previous session.
    """

    day = pd.Timestamp(as_of).date()
    return day - dt.timedelta(days=1) if at_open else day


def target_constraint_evidence(
    decision: PortfolioDecision,
    *,
    project_constraints: PortfolioConstraintSet | None,
    inputs: ConstraintInputs | None,
    as_of: Any,
    returns_through: Any | None = None,
) -> dict[str, Any] | None:
    """Run the target check with core inputs and return its evidence record.

    ``returns_through`` is the last date whose returns are known when the
    decision is made (see ``returns_known_through``); it defaults to ``as_of``.
    Returns ``None`` when neither layer declares a constraint.  Raises
    ``PortfolioConstraintViolation`` when a check fails and
    ``PortfolioConstraintError`` when inputs are missing or invalid.
    """

    layers = [project_constraints, decision.constraints]
    if not any(rule_set is not None and rule_set.constraints for rule_set in layers):
        return None
    if inputs is None:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING", "core constraint data is unavailable for target verification"
        )
    data = inputs.data(as_of, returns_through)
    held = sorted(symbol for symbol, weight in decision.target_weights.items() if weight != 0.0)
    estimates = inputs.risk_models(layers, held, data.returns_through)
    checks = verify_portfolio_constraints(
        decision,
        project_constraints=project_constraints,
        constraint_data=data,
        covariance_by_model={spec: estimate.covariance for spec, estimate in estimates.items()},
        as_of=as_of,
    )
    return _evidence("target", as_of, data, layers, checks, estimates, held)


def planned_constraint_evidence(
    decision: PortfolioDecision,
    planned_weights: Mapping[str, float],
    current_weights: Mapping[str, float],
    *,
    project_constraints: PortfolioConstraintSet | None,
    inputs: ConstraintInputs | None,
    as_of: Any,
    returns_through: Any | None = None,
) -> dict[str, Any] | None:
    """Run the planned-weight check with execution-date core inputs.

    Risk models cover every security held before or after the trades, so an
    exiting position is part of both the pre-trade and planned evaluation.
    ``returns_through`` is the last date whose returns are known when the
    orders execute (the previous session for an open execution); it defaults
    to ``as_of``.
    """

    layers = [project_constraints, decision.constraints]
    if not any(rule_set is not None and rule_set.constraints for rule_set in layers):
        return None
    if inputs is None:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING", "core constraint data is unavailable for planned verification"
        )
    data = inputs.data(as_of, returns_through)
    held = sorted(
        {symbol for symbol, weight in current_weights.items() if weight != 0.0}
        | {symbol for symbol, weight in planned_weights.items() if weight != 0.0}
    )
    estimates = inputs.risk_models(layers, held, data.returns_through)
    try:
        checks = verify_planned_portfolio_constraints(
            decision,
            planned_weights,
            current_weights,
            project_constraints=project_constraints,
            constraint_data=data,
            covariance_by_model={spec: estimate.covariance for spec, estimate in estimates.items()},
            as_of=as_of,
        )
    except PortfolioConstraintViolation as violation:
        # A blocked plan keeps the same evidence as a booked one, so the run
        # summary can rebuild and verify the inputs behind the block.
        violation.evidence = _evidence(
            "planned", as_of, data, layers, violation.checks, estimates, held
        )
        raise
    return _evidence("planned", as_of, data, layers, checks, estimates, held)


def _evidence(
    stage: str,
    as_of: Any,
    data: PortfolioConstraintData,
    layers: Sequence[PortfolioConstraintSet | None],
    checks: Sequence[ConstraintCheck],
    estimates: Mapping[RiskModelSpec, RiskModelEstimate],
    held: Sequence[str],
) -> dict[str, Any]:
    project, strategy = layers
    return {
        "stage": stage,
        "as_of": pd.Timestamp(as_of).date().isoformat(),
        "data_version": data.data_version,
        "returns_through": data.returns_through.isoformat(),
        "constraint_set_sha256": {
            "project": project.constraint_set_sha256 if project is not None else None,
            "strategy": strategy.constraint_set_sha256 if strategy is not None else None,
        },
        "benchmarks": {
            constraint.benchmark: data.benchmarks[constraint.benchmark].effective_date.isoformat()
            for rule_set in layers
            if rule_set is not None
            for constraint in rule_set.constraints
            if isinstance(constraint, BenchmarkDeviationConstraint)
            and constraint.benchmark in data.benchmarks
        },
        "checks": constraint_check_record(checks, max_bytes=EVIDENCE_CHECK_RECORD_BYTES),
        "binding": binding_checks(checks),
        "unclassified_symbols": unclassified_symbols(layers, data, held),
        "risk_models": [dict(estimate.diagnostics) for estimate in estimates.values()],
    }


def _constraint_set(
    value: PortfolioConstraintSet | Mapping[str, Any] | None,
) -> PortfolioConstraintSet | None:
    if isinstance(value, Mapping):
        return PortfolioConstraintSet.from_dict(value)
    if value is not None and not isinstance(value, PortfolioConstraintSet):
        raise TypeError("project_constraints must be PortfolioConstraintSet")
    return value
