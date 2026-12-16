"""Portfolio constraint objects, input data, and input validation for Strategy SDK v1.

The normative semantics are section 14 of ``docs/02_STRATEGY_SDK_V1_CONTRACT.md``.
Constraints are plain data from a closed set of kinds; this module never evaluates
portfolio weights against them.  It also builds the dated inputs those checks
need, from frames the core has already loaded: ``constraint_data_from_frames``
for classifications and benchmark weights, and ``risk_model_covariance`` for
risk budgets.  The strategy, the target check, and the planned check call these
same functions, so they see identical inputs.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import numbers
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, ClassVar, Iterable, Mapping, Sequence, Union

import numpy as np
import pandas as pd

SCHEMA_VERSION = 1
DEFAULT_TOLERANCE = 1e-6
MAX_TOLERANCE = 1e-4
BENCHMARK_SUM_TOLERANCE = 1e-3
UNCLASSIFIED_GROUP = "__unclassified__"

MISSING_POLICIES = frozenset({"reject", "unclassified_group"})
RISK_ESTIMATORS = frozenset({"sample"})
CHECK_LAYERS = frozenset({"project", "strategy"})
CHECK_STAGES = frozenset({"optimizer", "target", "planned"})
CHECK_STATUSES = frozenset({"pass", "fail", "improved", "not_evaluated"})

ERROR_CODES = frozenset(
    {
        "CONSTRAINT_SPEC_INVALID",
        "CONSTRAINT_DATA_MISSING",
        "CONSTRAINT_DATA_FUTURE",
        "CONSTRAINT_DATA_STALE",
        "CONSTRAINT_DATA_DUPLICATE",
        "CONSTRAINT_DATA_INVALID",
        "CONSTRAINT_DATA_VERSION_INVALID",
        "UNCLASSIFIED_SECURITY",
    }
)

# "<source>:<level>", for example "citics_2019:1".
_CLASSIFICATION_PATTERN = re.compile(r"^[a-z][a-z0-9_]*:[1-9]$")


class PortfolioConstraintError(ValueError):
    """Raised for an invalid constraint specification or constraint input data."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        constraint_id: str | None = None,
        subject: str | None = None,
    ) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown portfolio constraint error code: {code}")
        super().__init__(f"{code}: {message}")
        self.code = code
        self.constraint_id = constraint_id
        self.subject = subject

    def to_dict(self) -> dict[str, Any]:
        """Structured, JSON-ready form for run records, the API, and the workbench."""

        return {
            "code": self.code,
            "message": str(self),
            "constraint_id": self.constraint_id,
            "subject": self.subject,
        }


def _spec_error(message: str, constraint_id: str | None = None) -> PortfolioConstraintError:
    return PortfolioConstraintError("CONSTRAINT_SPEC_INVALID", message, constraint_id=constraint_id)


def canonical_json(value: Any) -> str:
    """Serialize JSON with sorted keys, no insignificant whitespace, and repr floats."""

    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _symbol(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("symbol must be a non-empty string")
    return value.strip().upper()


def _public_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.strip().startswith("_"):
        raise _spec_error(f"{label} must be a public identifier")
    return value.strip()


def _number(value: Any, label: str, constraint_id: str | None) -> float:
    # bool is an int subclass; True must not silently mean a 100% limit.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _spec_error(f"{label} must be a number", constraint_id)
    number = float(value)
    if not math.isfinite(number):
        raise _spec_error(f"{label} must be finite", constraint_id)
    return number


def _fraction(
    value: Any,
    label: str,
    constraint_id: str | None,
    *,
    positive: bool = False,
) -> float:
    number = _number(value, label, constraint_id)
    if number < 0 or number > 1 or (positive and number == 0):
        interval = "(0, 1]" if positive else "[0, 1]"
        raise _spec_error(f"{label} must be in {interval}", constraint_id)
    return number


def _optional_fraction(value: Any, label: str, constraint_id: str) -> float | None:
    return None if value is None else _fraction(value, label, constraint_id)


def _integer(value: Any, label: str, constraint_id: str | None, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _spec_error(f"{label} must be an integer >= {minimum}", constraint_id)
    return int(value)


def _classification_staleness(
    value: Any, classification: str | None, constraint_id: str
) -> int | None:
    if value is None:
        return None
    if classification is None:
        raise _spec_error(
            "classification_max_staleness_days requires a classification", constraint_id
        )
    return _integer(value, "classification_max_staleness_days", constraint_id, minimum=0)


def _with_classification_staleness(payload: dict[str, Any], limit: int | None) -> dict[str, Any]:
    # Omitted when unset, so rule sets written before the field keep their hash.
    if limit is not None:
        payload["classification_max_staleness_days"] = limit
    return payload


def _classification(value: Any, constraint_id: str, *, optional: bool) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not _CLASSIFICATION_PATTERN.match(value):
        raise _spec_error(
            "classification must look like '<source>:<level>', for example 'citics_2019:1'",
            constraint_id,
        )
    return value


def _groups(
    value: Any,
    constraint_id: str,
    *,
    securities: bool,
) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise _spec_error("groups must be a sequence of strings or None", constraint_id)
    groups: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _spec_error("groups must contain non-empty strings", constraint_id)
        # Without a classification, subjects are securities and follow symbol casing.
        groups.append(item.strip().upper() if securities else item.strip())
    if not groups:
        raise _spec_error("groups must not be empty; use None for every group", constraint_id)
    if len(groups) != len(set(groups)):
        raise _spec_error("groups must not repeat", constraint_id)
    return tuple(groups)


def _missing_policy(value: Any, constraint_id: str) -> str:
    if value not in MISSING_POLICIES:
        raise _spec_error(
            f"missing_policy must be one of {sorted(MISSING_POLICIES)}", constraint_id
        )
    return str(value)


def _reject_unknown_keys(payload: Mapping[str, Any], allowed: Iterable[str], label: str) -> None:
    unknown = sorted(set(payload) - set(allowed))
    if unknown:
        raise _spec_error(f"{label} has unknown fields: {unknown}")


@dataclass(frozen=True, kw_only=True)
class RiskModelSpec:
    """Covariance inputs that let the core rebuild a risk-budget calculation."""

    lookback: int
    minimum_observations: int
    estimator: str = "sample"

    def __post_init__(self) -> None:
        lookback = _integer(self.lookback, "risk_model.lookback", None, minimum=2)
        minimum = _integer(
            self.minimum_observations, "risk_model.minimum_observations", None, minimum=2
        )
        if minimum > lookback:
            raise _spec_error("risk_model.minimum_observations must not exceed lookback")
        if self.estimator not in RISK_ESTIMATORS:
            raise _spec_error(f"risk_model.estimator must be one of {sorted(RISK_ESTIMATORS)}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "lookback": self.lookback,
            "minimum_observations": self.minimum_observations,
            "estimator": self.estimator,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RiskModelSpec:
        _reject_unknown_keys(
            payload, ("lookback", "minimum_observations", "estimator"), "risk_model"
        )
        try:
            return cls(**dict(payload))
        except TypeError as exc:
            raise _spec_error(f"risk_model is incomplete: {exc}") from exc


@dataclass(frozen=True, kw_only=True)
class GroupWeightConstraint:
    """Bound the total weight of the securities in each selected group."""

    kind: ClassVar[str] = "group_weight"

    id: str
    classification: str
    groups: Sequence[str] | None = None
    lower: float | None = None
    upper: float | None = None
    missing_policy: str = "reject"
    classification_max_staleness_days: int | None = None

    def __post_init__(self) -> None:
        constraint_id = _public_id(self.id, "constraint id")
        object.__setattr__(self, "id", constraint_id)
        object.__setattr__(
            self,
            "classification",
            _classification(self.classification, constraint_id, optional=False),
        )
        object.__setattr__(self, "groups", _groups(self.groups, constraint_id, securities=False))
        lower = _optional_fraction(self.lower, "lower", constraint_id)
        upper = _optional_fraction(self.upper, "upper", constraint_id)
        if lower is None and upper is None:
            raise _spec_error("group_weight requires lower, upper, or both", constraint_id)
        if lower is not None and upper is not None and lower > upper:
            raise _spec_error("lower must not exceed upper", constraint_id)
        object.__setattr__(self, "lower", lower)
        object.__setattr__(self, "upper", upper)
        object.__setattr__(
            self, "missing_policy", _missing_policy(self.missing_policy, constraint_id)
        )
        object.__setattr__(
            self,
            "classification_max_staleness_days",
            _classification_staleness(
                self.classification_max_staleness_days, self.classification, constraint_id
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return _with_classification_staleness(
            {
                "kind": self.kind,
                "id": self.id,
                "classification": self.classification,
                "groups": None if self.groups is None else list(self.groups),
                "lower": self.lower,
                "upper": self.upper,
                "missing_policy": self.missing_policy,
            },
            self.classification_max_staleness_days,
        )


@dataclass(frozen=True, kw_only=True)
class BenchmarkDeviationConstraint:
    """Bound |portfolio weight - benchmark weight| per group, or per security."""

    kind: ClassVar[str] = "benchmark_deviation"

    id: str
    benchmark: str
    classification: str | None
    max_abs_deviation: float
    max_staleness_days: int
    groups: Sequence[str] | None = None
    missing_policy: str = "reject"
    classification_max_staleness_days: int | None = None

    def __post_init__(self) -> None:
        constraint_id = _public_id(self.id, "constraint id")
        object.__setattr__(self, "id", constraint_id)
        if not isinstance(self.benchmark, str) or not self.benchmark.strip():
            raise _spec_error("benchmark must be an index symbol", constraint_id)
        object.__setattr__(self, "benchmark", _symbol(self.benchmark))
        classification = _classification(self.classification, constraint_id, optional=True)
        object.__setattr__(self, "classification", classification)
        object.__setattr__(
            self, "groups", _groups(self.groups, constraint_id, securities=classification is None)
        )
        object.__setattr__(
            self,
            "max_abs_deviation",
            _fraction(self.max_abs_deviation, "max_abs_deviation", constraint_id, positive=True),
        )
        object.__setattr__(
            self,
            "max_staleness_days",
            _integer(self.max_staleness_days, "max_staleness_days", constraint_id, minimum=0),
        )
        object.__setattr__(
            self, "missing_policy", _missing_policy(self.missing_policy, constraint_id)
        )
        object.__setattr__(
            self,
            "classification_max_staleness_days",
            _classification_staleness(
                self.classification_max_staleness_days, self.classification, constraint_id
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return _with_classification_staleness(
            {
                "kind": self.kind,
                "id": self.id,
                "benchmark": self.benchmark,
                "classification": self.classification,
                "groups": None if self.groups is None else list(self.groups),
                "max_abs_deviation": self.max_abs_deviation,
                "max_staleness_days": self.max_staleness_days,
                "missing_policy": self.missing_policy,
            },
            self.classification_max_staleness_days,
        )


@dataclass(frozen=True, kw_only=True)
class RiskBudgetConstraint:
    """Cap the share of portfolio variance contributed by a group or security."""

    kind: ClassVar[str] = "risk_budget"

    id: str
    classification: str | None
    upper: float
    risk_model: RiskModelSpec
    groups: Sequence[str] | None = None
    missing_policy: str = "reject"
    classification_max_staleness_days: int | None = None

    def __post_init__(self) -> None:
        constraint_id = _public_id(self.id, "constraint id")
        object.__setattr__(self, "id", constraint_id)
        classification = _classification(self.classification, constraint_id, optional=True)
        object.__setattr__(self, "classification", classification)
        object.__setattr__(
            self, "groups", _groups(self.groups, constraint_id, securities=classification is None)
        )
        object.__setattr__(self, "upper", _fraction(self.upper, "upper", constraint_id))
        if not isinstance(self.risk_model, RiskModelSpec):
            raise _spec_error("risk_model must be a RiskModelSpec", constraint_id)
        object.__setattr__(
            self, "missing_policy", _missing_policy(self.missing_policy, constraint_id)
        )
        object.__setattr__(
            self,
            "classification_max_staleness_days",
            _classification_staleness(
                self.classification_max_staleness_days, self.classification, constraint_id
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return _with_classification_staleness(
            {
                "kind": self.kind,
                "id": self.id,
                "classification": self.classification,
                "groups": None if self.groups is None else list(self.groups),
                "upper": self.upper,
                "risk_model": self.risk_model.to_dict(),
                "missing_policy": self.missing_policy,
            },
            self.classification_max_staleness_days,
        )


PortfolioConstraint = Union[
    GroupWeightConstraint, BenchmarkDeviationConstraint, RiskBudgetConstraint
]
_CONSTRAINT_TYPES: dict[str, type] = {
    GroupWeightConstraint.kind: GroupWeightConstraint,
    BenchmarkDeviationConstraint.kind: BenchmarkDeviationConstraint,
    RiskBudgetConstraint.kind: RiskBudgetConstraint,
}
CONSTRAINT_KINDS = frozenset(_CONSTRAINT_TYPES)


def _constraint_from_dict(payload: Any) -> PortfolioConstraint:
    if not isinstance(payload, Mapping):
        raise _spec_error("each constraint must be an object")
    kind = payload.get("kind")
    constraint_type = _CONSTRAINT_TYPES.get(kind) if isinstance(kind, str) else None
    if constraint_type is None:
        raise _spec_error(f"constraint kind must be one of {sorted(CONSTRAINT_KINDS)}")
    fields = {key: value for key, value in payload.items() if key != "kind"}
    allowed = set(constraint_type.__dataclass_fields__) - {"kind"}
    _reject_unknown_keys(fields, allowed, f"{kind} constraint")
    if constraint_type is RiskBudgetConstraint and isinstance(fields.get("risk_model"), Mapping):
        fields["risk_model"] = RiskModelSpec.from_dict(fields["risk_model"])
    try:
        return constraint_type(**fields)
    except TypeError as exc:
        raise _spec_error(f"{kind} constraint is incomplete: {exc}") from exc


@dataclass(frozen=True, kw_only=True)
class PortfolioConstraintSet:
    """A date-independent rule set; one layer of hard portfolio constraints."""

    constraints: Sequence[PortfolioConstraint] = ()
    schema_version: int = SCHEMA_VERSION
    tolerance: float = DEFAULT_TOLERANCE

    def __post_init__(self) -> None:
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != SCHEMA_VERSION
        ):
            raise _spec_error(f"schema_version must be {SCHEMA_VERSION}")
        tolerance = _number(self.tolerance, "tolerance", None)
        if tolerance <= 0 or tolerance > MAX_TOLERANCE:
            raise _spec_error(f"tolerance must be in (0, {MAX_TOLERANCE:g}]")
        object.__setattr__(self, "tolerance", tolerance)
        constraints = tuple(self.constraints)
        seen: set[str] = set()
        for constraint in constraints:
            if not isinstance(constraint, tuple(_CONSTRAINT_TYPES.values())):
                raise _spec_error("constraints must be portfolio constraint objects")
            if constraint.id in seen:
                raise _spec_error(f"duplicate constraint id {constraint.id!r}", constraint.id)
            seen.add(constraint.id)
        object.__setattr__(self, "constraints", constraints)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "tolerance": self.tolerance,
            "constraints": [constraint.to_dict() for constraint in self.constraints],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PortfolioConstraintSet:
        if not isinstance(payload, Mapping):
            raise _spec_error("constraint set must be an object")
        _reject_unknown_keys(
            payload, ("schema_version", "tolerance", "constraints"), "constraint set"
        )
        raw_constraints = payload.get("constraints", ())
        if isinstance(raw_constraints, (str, Mapping)) or not isinstance(raw_constraints, Iterable):
            raise _spec_error("constraints must be a list")
        return cls(
            constraints=tuple(_constraint_from_dict(item) for item in raw_constraints),
            schema_version=payload.get("schema_version", SCHEMA_VERSION),
            tolerance=payload.get("tolerance", DEFAULT_TOLERANCE),
        )

    @property
    def constraint_set_sha256(self) -> str:
        return _sha256(self.to_dict())

    @property
    def classifications(self) -> tuple[str, ...]:
        """Classification identifiers the data adapter must load."""

        return tuple(
            sorted({c.classification for c in self.constraints if c.classification is not None})
        )

    @property
    def benchmarks(self) -> tuple[str, ...]:
        """Benchmark symbols the data adapter must load."""

        return tuple(
            sorted(
                {
                    c.benchmark
                    for c in self.constraints
                    if isinstance(c, BenchmarkDeviationConstraint)
                }
            )
        )


def _date(value: Any, label: str) -> dt.date:
    # datetime and pandas.Timestamp are date subclasses; keep only the calendar day.
    result: Any = None
    if isinstance(value, dt.datetime):
        result = value.date()
    elif isinstance(value, dt.date):
        result = value
    elif isinstance(value, str):
        try:
            result = dt.date.fromisoformat(value)
        except ValueError:
            pass
    # pandas.NaT is a datetime-like object, but is not a calendar day.  The
    # self-inequality check is deliberate: NaT is the only supported date-like
    # value with this behaviour.
    if isinstance(result, dt.date) and result == result:
        return result
    raise PortfolioConstraintError("CONSTRAINT_DATA_INVALID", f"{label} must be an ISO date")


def _source_version(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", f"{label} source_version must be non-empty"
        )
    return value.strip()


def _unique_symbol_items(items: Any, label: str) -> list[tuple[str, Any]]:
    """Normalize symbols in a mapping or (symbol, value) pairs and reject duplicates."""

    pairs = items.items() if isinstance(items, Mapping) else items
    result: list[tuple[str, Any]] = []
    seen: set[str] = set()
    for pair in pairs:
        try:
            raw_symbol, value = pair
            symbol = _symbol(raw_symbol)
        except (TypeError, ValueError) as exc:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_INVALID", f"{label} contains a malformed symbol entry"
            ) from exc
        if symbol in seen:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_DUPLICATE",
                f"{label} lists {symbol} more than once",
                subject=symbol,
            )
        seen.add(symbol)
        result.append((symbol, value))
    return result


@dataclass(frozen=True, kw_only=True)
class ClassificationSnapshot:
    """Point-in-time symbol -> group mapping for one classification scheme.

    ``effective_date`` is the latest date among the symbols' codes.  A symbol
    whose code is older carries its own date in ``symbol_dates``; symbols
    absent from it are dated ``effective_date``.  Entries equal to
    ``effective_date`` are dropped, so a snapshot whose symbols share one date
    has the same canonical form, and ``data_version``, as one without the field.
    """

    classification: str
    effective_date: dt.date
    groups: Mapping[str, str]
    source_version: str
    symbol_dates: Mapping[str, dt.date] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.classification, str) or not _CLASSIFICATION_PATTERN.match(
            self.classification
        ):
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_INVALID", "classification identifier is malformed"
            )
        label = f"classification {self.classification}"
        object.__setattr__(self, "effective_date", _date(self.effective_date, label))
        groups: dict[str, str] = {}
        for symbol, group in _unique_symbol_items(self.groups, label):
            if not isinstance(group, str) or not group.strip():
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID", f"{label} has no group for {symbol}", subject=symbol
                )
            if group.strip() == UNCLASSIFIED_GROUP:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{label} must not assign the reserved group {UNCLASSIFIED_GROUP}",
                    subject=symbol,
                )
            groups[symbol] = group.strip()
        object.__setattr__(self, "groups", MappingProxyType(groups))
        object.__setattr__(self, "source_version", _source_version(self.source_version, label))
        older: dict[str, dt.date] = {}
        for symbol, value in _unique_symbol_items(self.symbol_dates or {}, label):
            if symbol not in groups:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{label} dates {symbol}, which has no group",
                    subject=symbol,
                )
            date = _date(value, f"{label} date of {symbol}")
            if date > self.effective_date:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{label} dates {symbol} {date.isoformat()}, after its effective date "
                    f"{self.effective_date.isoformat()}",
                    subject=symbol,
                )
            if date < self.effective_date:
                older[symbol] = date
        object.__setattr__(self, "symbol_dates", MappingProxyType(older))

    def date_of(self, symbol: str) -> dt.date:
        """The date of ``symbol``'s group code."""

        return self.symbol_dates.get(symbol, self.effective_date)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "classification": self.classification,
            "effective_date": self.effective_date.isoformat(),
            "groups": dict(sorted(self.groups.items())),
            "source_version": self.source_version,
        }
        if self.symbol_dates:
            payload["symbol_dates"] = {
                symbol: date.isoformat() for symbol, date in sorted(self.symbol_dates.items())
            }
        return payload


@dataclass(frozen=True, kw_only=True)
class BenchmarkSnapshot:
    """Point-in-time benchmark weights expressed as fractions."""

    benchmark: str
    effective_date: dt.date
    weights: Mapping[str, float]
    source_version: str

    def __post_init__(self) -> None:
        if not isinstance(self.benchmark, str) or not self.benchmark.strip():
            raise PortfolioConstraintError("CONSTRAINT_DATA_INVALID", "benchmark must be a symbol")
        object.__setattr__(self, "benchmark", _symbol(self.benchmark))
        label = f"benchmark {self.benchmark}"
        object.__setattr__(self, "effective_date", _date(self.effective_date, label))
        weights: dict[str, float] = {}
        for symbol, raw_weight in _unique_symbol_items(self.weights, label):
            if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{label} weight for {symbol} is not a number",
                    subject=symbol,
                )
            weight = float(raw_weight)
            if not math.isfinite(weight) or weight < 0:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{label} weight for {symbol} must be finite and non-negative",
                    subject=symbol,
                )
            weights[symbol] = weight
        total = math.fsum(weights.values())
        # Percent-to-fraction conversion belongs to the adapter; never renormalize here.
        if abs(total - 1.0) > BENCHMARK_SUM_TOLERANCE:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_INVALID",
                f"{label} weights sum to {total:.6g}, outside 1 +/- {BENCHMARK_SUM_TOLERANCE:g}",
            )
        object.__setattr__(self, "weights", MappingProxyType(weights))
        object.__setattr__(self, "source_version", _source_version(self.source_version, label))

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark": self.benchmark,
            "effective_date": self.effective_date.isoformat(),
            "weights": dict(sorted(self.weights.items())),
            "source_version": self.source_version,
        }


@dataclass(frozen=True, kw_only=True)
class PortfolioConstraintData:
    """Standardized classification and benchmark inputs for one decision date.

    ``data_version`` is computed from the snapshots when omitted.  A supplied
    value, for example from a frozen Run, must match the snapshot contents.

    ``returns_through`` is the last date whose returns are known when the
    decision is made: ``as_of`` at the close, the previous session at the open.
    Risk-budget covariances, in the optimizer and in the core, use returns up
    to this date only.  It describes when the decision is made rather than
    the snapshots, so it is not part of ``data_version``.
    """

    as_of: dt.date
    classifications: Mapping[str, ClassificationSnapshot]
    benchmarks: Mapping[str, BenchmarkSnapshot]
    data_version: str | None = None
    returns_through: dt.date | None = None

    def __post_init__(self) -> None:
        as_of = _date(self.as_of, "as_of")
        object.__setattr__(self, "as_of", as_of)
        returns_through = (
            as_of if self.returns_through is None else _date(self.returns_through, "returns_through")
        )
        if returns_through > as_of:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_FUTURE",
                f"returns_through {returns_through.isoformat()} is after as_of {as_of.isoformat()}",
            )
        object.__setattr__(self, "returns_through", returns_through)
        classifications = self._keyed(
            self.classifications, ClassificationSnapshot, "classification", as_of
        )
        benchmarks = self._keyed(self.benchmarks, BenchmarkSnapshot, "benchmark", as_of)
        object.__setattr__(self, "classifications", MappingProxyType(classifications))
        object.__setattr__(self, "benchmarks", MappingProxyType(benchmarks))
        computed = _sha256(self._content())
        if self.data_version is not None and self.data_version != computed:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_VERSION_INVALID",
                "data_version does not match the snapshot contents",
            )
        object.__setattr__(self, "data_version", computed)

    @staticmethod
    def _keyed(
        snapshots: Mapping[str, Any],
        snapshot_type: type,
        key_field: str,
        as_of: dt.date,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, snapshot in dict(snapshots).items():
            if not isinstance(snapshot, snapshot_type):
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{key_field} {key} is not a {snapshot_type.__name__}",
                )
            if getattr(snapshot, key_field) != key:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"{key_field} key {key!r} does not match its snapshot",
                )
            if snapshot.effective_date > as_of:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_FUTURE",
                    f"{key_field} {key} is effective {snapshot.effective_date.isoformat()}, "
                    f"after as_of {as_of.isoformat()}",
                )
            result[key] = snapshot
        return result

    def _content(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "classifications": {
                key: value.to_dict() for key, value in sorted(self.classifications.items())
            },
            "benchmarks": {key: value.to_dict() for key, value in sorted(self.benchmarks.items())},
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self._content(),
            "data_version": self.data_version,
            "returns_through": self.returns_through.isoformat(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PortfolioConstraintData:
        if not isinstance(payload, Mapping):
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_INVALID", "constraint data must be an object"
            )
        unknown = sorted(
            set(payload)
            - {"as_of", "classifications", "benchmarks", "data_version", "returns_through"}
        )
        if unknown:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_INVALID", f"constraint data has unknown fields: {unknown}"
            )
        try:
            return cls(
                as_of=payload["as_of"],
                classifications={
                    key: ClassificationSnapshot(**value)
                    for key, value in dict(payload.get("classifications") or {}).items()
                },
                benchmarks={
                    key: BenchmarkSnapshot(**value)
                    for key, value in dict(payload.get("benchmarks") or {}).items()
                },
                data_version=payload.get("data_version"),
                returns_through=payload.get("returns_through"),
            )
        except (KeyError, TypeError) as exc:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_INVALID", f"constraint data is malformed: {exc}"
            ) from exc

    def group_map(
        self,
        classification: str,
        symbols: Iterable[str],
        *,
        missing_policy: str = "reject",
        constraint_id: str | None = None,
    ) -> dict[str, str]:
        """Resolve each symbol's group, applying the constraint's missing policy."""

        snapshot = self.classifications.get(classification)
        if snapshot is None:
            raise PortfolioConstraintError(
                "CONSTRAINT_DATA_MISSING",
                f"classification {classification} is not loaded; declare it in "
                "DATA_REQUIREMENTS['daily_factors'] and sync it with the data recipe",
                constraint_id=constraint_id,
            )
        result: dict[str, str] = {}
        for raw_symbol in symbols:
            try:
                symbol = _symbol(raw_symbol)
            except (TypeError, ValueError) as exc:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID", "requested symbols must be non-empty strings"
                ) from exc
            group = snapshot.groups.get(symbol)
            if group is None:
                if missing_policy != "unclassified_group":
                    raise PortfolioConstraintError(
                        "UNCLASSIFIED_SECURITY",
                        f"{symbol} has no group in {classification}",
                        constraint_id=constraint_id,
                        subject=symbol,
                    )
                group = UNCLASSIFIED_GROUP
            result[symbol] = group
        return result


def validate_constraint_data(
    constraint_set: PortfolioConstraintSet,
    data: PortfolioConstraintData,
    symbols: Iterable[str],
) -> None:
    """Check that ``data`` can evaluate every constraint for ``symbols``.

    ``symbols`` are the securities with non-zero weight in the vector to be
    checked, including holdings that are leaving the portfolio.  Benchmark
    members are added for grouped deviation constraints because their benchmark
    weight also needs a group.  The first problem raises ``PortfolioConstraintError``.
    """

    try:
        held = sorted({_symbol(symbol) for symbol in symbols})
    except (TypeError, ValueError) as exc:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", "requested symbols must be non-empty strings"
        ) from exc
    for constraint in constraint_set.constraints:
        members = list(held)
        if isinstance(constraint, BenchmarkDeviationConstraint):
            snapshot = data.benchmarks.get(constraint.benchmark)
            if snapshot is None:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_MISSING",
                    f"benchmark {constraint.benchmark} weights are not loaded; declare it in "
                    "DATA_REQUIREMENTS['index_components'] and sync index weights",
                    constraint_id=constraint.id,
                )
            age = (data.as_of - snapshot.effective_date).days
            if age > constraint.max_staleness_days:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_STALE",
                    f"benchmark {constraint.benchmark} weights are {age} days old; "
                    f"limit is {constraint.max_staleness_days}",
                    constraint_id=constraint.id,
                )
            members.extend(symbol for symbol, weight in snapshot.weights.items() if weight > 0)
        if constraint.classification is not None:
            groups = data.group_map(
                constraint.classification,
                sorted(set(members)),
                missing_policy=constraint.missing_policy,
                constraint_id=constraint.id,
            )
            limit = constraint.classification_max_staleness_days
            if limit is not None:
                snapshot = data.classifications[constraint.classification]
                for symbol, group in groups.items():
                    if group == UNCLASSIFIED_GROUP:
                        continue
                    age = (data.as_of - snapshot.date_of(symbol)).days
                    if age > limit:
                        raise PortfolioConstraintError(
                            "CONSTRAINT_DATA_STALE",
                            f"{symbol}'s {constraint.classification} group is {age} days old; "
                            f"limit is {limit}",
                            constraint_id=constraint.id,
                            subject=symbol,
                        )


CLASSIFICATION_SOURCE_DATASET = "rq.daily_factors"
BENCHMARK_SOURCE_DATASET = "rq.index_components"


def constraint_data_from_frames(
    as_of: Any,
    *,
    daily_factors: pd.DataFrame | None = None,
    index_components: pd.DataFrame | None = None,
    returns_through: Any | None = None,
) -> PortfolioConstraintData:
    """Build the constraint data visible at ``as_of`` from loaded runtime frames.

    Classifications are the ``daily_factors`` fields named ``<source>:<level>``,
    whose values are numeric group codes; each symbol takes its latest code on
    or before ``as_of``, and two rows for one symbol on that date raise
    ``CONSTRAINT_DATA_DUPLICATE``.  Benchmarks are the ``index_components`` indexes that
    carry a ``weight`` column; each uses its latest weighted snapshot on or
    before ``as_of``.

    Every loaded classification and benchmark is included, whether or not a
    particular rule set needs it.  The strategy, the target check, and the
    planned check therefore build identical data, and an identical
    ``data_version``, from the same frames and date.
    """

    decision_date = _date(as_of, "as_of")
    cutoff = pd.Timestamp(decision_date)
    classifications: dict[str, ClassificationSnapshot] = {}
    factors = _dated_frame(daily_factors, ("date", "symbol", "field", "value"), "daily factors")
    if factors is not None:
        factors = factors.loc[factors["date"].le(cutoff) & factors["value"].notna()]
        fields = factors["field"].astype(str)
        for classification in sorted(
            field for field in fields.unique() if _CLASSIFICATION_PATTERN.match(field)
        ):
            rows = factors.loc[fields.eq(classification)].sort_values(
                ["date", "symbol"], kind="mergesort"
            )
            latest = rows.drop_duplicates("symbol", keep="last")
            # Two rows for one symbol on its latest date would let row order
            # pick the group, so the snapshot is rejected instead.
            current = rows.merge(latest[["symbol", "date"]], on=["symbol", "date"])
            repeated = sorted(current.loc[current["symbol"].duplicated(), "symbol"].astype(str))
            if repeated:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_DUPLICATE",
                    f"classification {classification} lists {repeated[0]} more than once on "
                    f"{latest.loc[latest['symbol'].eq(repeated[0]), 'date'].iloc[0].date().isoformat()}",
                    subject=repeated[0],
                )
            classifications[classification] = ClassificationSnapshot(
                classification=classification,
                effective_date=latest["date"].max(),
                groups={
                    symbol: _group_code(value, classification, symbol)
                    for symbol, value in zip(latest["symbol"], latest["value"])
                },
                source_version=CLASSIFICATION_SOURCE_DATASET,
                symbol_dates=dict(zip(latest["symbol"], latest["date"])),
            )

    benchmarks: dict[str, BenchmarkSnapshot] = {}
    components = _dated_frame(
        index_components, ("date", "index_symbol", "symbol"), "index components"
    )
    if components is not None and "weight" in components:
        weights = pd.to_numeric(components["weight"], errors="coerce")
        dated = components.assign(weight=weights).loc[components["date"].le(cutoff)]
        for benchmark, rows in dated.groupby("index_symbol", sort=True):
            # A weighted snapshot is a date on which any member has a weight;
            # membership-only dates are skipped.  On the chosen date every
            # member must have a weight (contract 14.4).
            weighted_dates = rows.loc[rows["weight"].notna(), "date"]
            if weighted_dates.empty:
                continue
            latest_date = weighted_dates.max()
            snapshot = rows.loc[rows["date"].eq(latest_date)]
            unweighted = sorted(snapshot.loc[snapshot["weight"].isna(), "symbol"].astype(str))
            if unweighted:
                raise PortfolioConstraintError(
                    "CONSTRAINT_DATA_INVALID",
                    f"benchmark {benchmark} snapshot {latest_date.date().isoformat()} lacks "
                    f"weights for {unweighted[:5]}",
                    subject=unweighted[0],
                )
            benchmarks[str(benchmark)] = BenchmarkSnapshot(
                benchmark=str(benchmark),
                effective_date=latest_date,
                weights=list(zip(snapshot["symbol"], snapshot["weight"].astype(float).tolist())),
                source_version=BENCHMARK_SOURCE_DATASET,
            )

    return PortfolioConstraintData(
        as_of=decision_date,
        classifications=classifications,
        benchmarks=benchmarks,
        returns_through=returns_through,
    )


@dataclass(frozen=True)
class RiskModelEstimate:
    """A risk-budget covariance plus the record of how it was estimated."""

    covariance: pd.DataFrame
    diagnostics: Mapping[str, Any]


def risk_model_covariance(
    returns: pd.DataFrame,
    symbols: Iterable[str],
    risk_model: RiskModelSpec,
    *,
    as_of: Any,
    periods_per_year: int = 252,
) -> pd.DataFrame:
    """Return the labelled covariance a risk-budget constraint is checked with.

    See ``estimate_risk_model``, which also returns the estimation diagnostics.
    """

    return estimate_risk_model(
        returns, symbols, risk_model, as_of=as_of, periods_per_year=periods_per_year
    ).covariance


def estimate_risk_model(
    returns: pd.DataFrame,
    symbols: Iterable[str],
    risk_model: RiskModelSpec,
    *,
    as_of: Any,
    periods_per_year: int = 252,
) -> RiskModelEstimate:
    """Estimate the covariance for one ``RiskModelSpec`` and record how.

    ``returns`` holds adjusted daily returns, one row per session and one column
    per symbol.  The window is the last ``risk_model.lookback`` sessions on or
    before ``as_of``, chosen by date whatever the row order.  Only rows within
    that window with a return for every requested symbol count towards
    ``risk_model.minimum_observations``; incomplete rows are dropped, never
    replaced by older sessions.  A matrix that is not positive definite is
    repaired by raising its eigenvalues to a small floor.  The diagnostics record
    the window, the dropped sessions, and whether a repair was applied.
    """

    if not isinstance(risk_model, RiskModelSpec):
        raise TypeError("risk_model must be a RiskModelSpec")
    if not isinstance(returns, pd.DataFrame):
        raise TypeError("returns must be a pandas DataFrame indexed by session date")
    if isinstance(periods_per_year, bool) or not isinstance(periods_per_year, int) or periods_per_year < 1:
        raise ValueError("periods_per_year must be a positive integer")
    names = [_symbol(symbol) for symbol in symbols]
    if not names or len(set(names)) != len(names):
        raise ValueError("risk model symbols must be unique and non-empty")

    frame = returns.copy()
    index = pd.to_datetime(frame.index, errors="coerce")
    if index.isna().any():
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", "returns must have valid session dates"
        )
    # One row per session: timestamps within one date are the same session.
    index = index.normalize()
    if index.duplicated().any():
        duplicate = index[index.duplicated()][0].date().isoformat()
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID",
            f"returns must have one row per session date; {duplicate} appears more than once",
        )
    frame.index = index
    columns = [str(column).strip().upper() for column in frame.columns]
    if len(set(columns)) != len(columns):
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", "returns columns must be unique symbols"
        )
    frame.columns = columns
    missing = sorted(set(names) - set(columns))
    if missing:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING",
            f"returns are missing symbols required by the risk model: {missing}",
            subject=missing[0],
        )

    cutoff = pd.Timestamp(_date(as_of, "as_of"))
    window = (
        frame.loc[frame.index <= cutoff, names]
        .sort_index(kind="mergesort")
        .tail(risk_model.lookback)
        .apply(pd.to_numeric, errors="coerce")
    )
    if np.isinf(window.to_numpy(dtype=float)).any():
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", "returns contain infinite values"
        )
    complete = window.dropna(how="any")
    if len(complete) < risk_model.minimum_observations:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING",
            f"risk model needs {risk_model.minimum_observations} complete sessions within "
            f"the last {risk_model.lookback} sessions; got {len(complete)}",
        )

    covariance = complete.cov().to_numpy(dtype=float) * float(periods_per_year)
    covariance = (covariance + covariance.T) / 2.0
    eigenvalues, eigenvectors = np.linalg.eigh(covariance)
    minimum_before = float(eigenvalues.min())
    floor = max(float(eigenvalues.max()) * 1e-10, 1e-12)
    repaired = minimum_before < floor
    if repaired:
        covariance = eigenvectors @ np.diag(np.maximum(eigenvalues, floor)) @ eigenvectors.T
        covariance = (covariance + covariance.T) / 2.0
    dropped = window.index.difference(complete.index)
    diagnostics = {
        "risk_model": risk_model.to_dict(),
        "as_of": cutoff.date().isoformat(),
        "symbols": len(names),
        "window_start": window.index.min().date().isoformat(),
        "window_end": window.index.max().date().isoformat(),
        "window_sessions": int(len(window)),
        "complete_sessions": int(len(complete)),
        "dropped_incomplete_sessions": [value.date().isoformat() for value in dropped[:20]],
        "dropped_incomplete_session_count": int(len(dropped)),
        "periods_per_year": periods_per_year,
        "covariance_repaired": repaired,
        "minimum_eigenvalue_before": minimum_before,
        "eigenvalue_floor": floor if repaired else None,
    }
    return RiskModelEstimate(
        covariance=pd.DataFrame(covariance, index=names, columns=names),
        diagnostics=diagnostics,
    )


def _risk_models(constraint_sets: Iterable[PortfolioConstraintSet | None]) -> list[RiskModelSpec]:
    specs = {
        constraint.risk_model
        for constraint_set in constraint_sets
        if constraint_set is not None
        for constraint in constraint_set.constraints
        if isinstance(constraint, RiskBudgetConstraint)
    }
    return sorted(specs, key=lambda item: (item.lookback, item.minimum_observations))


def estimate_risk_models(
    constraint_sets: Iterable[PortfolioConstraintSet | None],
    returns: pd.DataFrame,
    symbols: Iterable[str],
    *,
    as_of: Any,
    periods_per_year: int = 252,
) -> dict[RiskModelSpec, RiskModelEstimate]:
    """Estimate one risk model per distinct ``RiskModelSpec`` used by the given sets."""

    names = list(symbols)
    return {
        spec: estimate_risk_model(
            returns, names, spec, as_of=as_of, periods_per_year=periods_per_year
        )
        for spec in _risk_models(constraint_sets)
    }


def risk_model_covariances(
    constraint_sets: Iterable[PortfolioConstraintSet | None],
    returns: pd.DataFrame,
    symbols: Iterable[str],
    *,
    as_of: Any,
    periods_per_year: int = 252,
) -> dict[RiskModelSpec, pd.DataFrame]:
    """Build one covariance per distinct ``RiskModelSpec`` used by the given sets."""

    return {
        spec: estimate.covariance
        for spec, estimate in estimate_risk_models(
            constraint_sets, returns, symbols, as_of=as_of, periods_per_year=periods_per_year
        ).items()
    }


def returns_from_bars(bars: pd.DataFrame, *, field: str = "close") -> pd.DataFrame:
    """Daily simple returns, one row per session and one column per symbol.

    ``bars`` are runtime bars with ``date``, ``symbol``, and the adjusted
    ``field``.  A missing price leaves a missing return on that session and the
    next; nothing is filled.  This is the single definition the core uses.
    Strategy code gets the same values from
    ``context.history(field, ...).pct_change(fill_method=None)``; pandas'
    default ``pct_change()`` pads missing prices and reports a zero return instead.
    """

    if not isinstance(bars, pd.DataFrame):
        raise TypeError("bars must be a pandas DataFrame")
    if bars.empty:
        return pd.DataFrame()
    missing = sorted({"date", "symbol", field} - set(bars.columns))
    if missing:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_MISSING", f"bars are missing columns needed for returns: {missing}"
        )
    frame = bars.loc[:, ["date", "symbol", field]].copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.normalize()
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    frame[field] = pd.to_numeric(frame[field], errors="coerce")
    prices = (
        frame.dropna(subset=["date"])
        .drop_duplicates(["date", "symbol"], keep="last")
        .pivot(index="date", columns="symbol", values=field)
        .sort_index()
    )
    prices = prices.where(prices > 0)
    return prices.pct_change(fill_method=None).iloc[1:]


def unclassified_symbols(
    constraint_sets: Iterable[PortfolioConstraintSet | None],
    data: PortfolioConstraintData,
    symbols: Iterable[str],
) -> dict[str, list[str]]:
    """Symbols placed in the reserved unclassified group, by classification.

    Only constraints with ``missing_policy="unclassified_group"`` place a
    security there; the result lets run records name those securities.
    """

    requested = sorted({_symbol(symbol) for symbol in symbols})
    result: dict[str, set[str]] = {}
    for constraint_set in constraint_sets:
        if constraint_set is None:
            continue
        for constraint in constraint_set.constraints:
            if constraint.classification is None or constraint.missing_policy != "unclassified_group":
                continue
            snapshot = data.classifications.get(constraint.classification)
            groups = snapshot.groups if snapshot is not None else {}
            missing = [symbol for symbol in requested if symbol not in groups]
            if missing:
                result.setdefault(constraint.classification, set()).update(missing)
    return {key: sorted(value) for key, value in sorted(result.items())}


def _dated_frame(
    value: pd.DataFrame | None, required: Sequence[str], label: str
) -> pd.DataFrame | None:
    if value is None:
        return None
    if not isinstance(value, pd.DataFrame):
        raise TypeError(f"{label} must be a pandas DataFrame")
    if value.empty:
        return None
    missing = sorted(set(required) - set(value.columns))
    if missing:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID", f"{label} are missing columns: {missing}"
        )
    frame = value.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.normalize()
    if frame["date"].isna().any():
        raise PortfolioConstraintError("CONSTRAINT_DATA_INVALID", f"{label} contain invalid dates")
    for column in ("symbol", "index_symbol"):
        if column in frame:
            frame[column] = frame[column].astype(str).str.strip().str.upper()
    return frame


def _group_code(value: Any, classification: str, symbol: str) -> str:
    """Render a numeric provider group code, for example ``62.0`` -> ``"62"``."""

    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID",
            f"classification {classification} code for {symbol} is not a number",
            subject=symbol,
        )
    number = float(value)
    if not math.isfinite(number) or not number.is_integer() or number < 0:
        raise PortfolioConstraintError(
            "CONSTRAINT_DATA_INVALID",
            f"classification {classification} code for {symbol} must be a non-negative integer",
            subject=symbol,
        )
    return str(int(number))


def bound_slack(actual: float, lower: float | None, upper: float | None) -> float:
    """Distance from ``actual`` to its nearest bound; negative when outside."""

    distances = []
    if lower is not None:
        distances.append(actual - lower)
    if upper is not None:
        distances.append(upper - actual)
    if not distances:
        raise ValueError("a bound check needs lower, upper, or both")
    return min(distances)


def _optional_finite(value: Any, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"constraint check {label} must be finite or None")
    return float(value)


@dataclass(frozen=True, kw_only=True)
class ConstraintCheck:
    """One evaluated constraint for one subject at one stage."""

    layer: str
    constraint_id: str
    kind: str
    stage: str
    subject: str
    actual: float | None
    lower: float | None
    upper: float | None
    tolerance: float
    slack: float | None
    status: str
    constraint_set_sha256: str
    data_version: str | None = None
    reference: float | None = None
    reason_code: str | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if self.layer not in CHECK_LAYERS:
            raise ValueError(f"constraint check layer must be one of {sorted(CHECK_LAYERS)}")
        if self.kind not in CONSTRAINT_KINDS:
            raise ValueError(f"constraint check kind must be one of {sorted(CONSTRAINT_KINDS)}")
        if self.stage not in CHECK_STAGES:
            raise ValueError(f"constraint check stage must be one of {sorted(CHECK_STAGES)}")
        if self.status not in CHECK_STATUSES:
            raise ValueError(f"constraint check status must be one of {sorted(CHECK_STATUSES)}")
        for label in ("actual", "lower", "upper", "slack", "reference"):
            object.__setattr__(self, label, _optional_finite(getattr(self, label), label))
        tolerance = _optional_finite(self.tolerance, "tolerance")
        if tolerance is None or tolerance <= 0 or tolerance > MAX_TOLERANCE:
            raise ValueError(f"constraint check tolerance must be in (0, {MAX_TOLERANCE:g}]")
        object.__setattr__(self, "tolerance", tolerance)
        if self.status == "not_evaluated":
            if not self.reason_code:
                raise ValueError("a not_evaluated check requires reason_code")
            return
        if self.actual is None or self.slack is None:
            raise ValueError(f"a {self.status} check requires actual and slack")
        if self.lower is None and self.upper is None:
            raise ValueError(f"a {self.status} check requires lower, upper, or both")
        expected = bound_slack(self.actual, self.lower, self.upper)
        if abs(expected - self.slack) > 1e-12:
            raise ValueError("constraint check slack does not match actual and bounds")
        within = self.slack >= -self.tolerance
        if self.status == "pass" and not within:
            raise ValueError("a passing check must have slack >= -tolerance")
        if self.status in {"fail", "improved"} and within:
            raise ValueError(f"a {self.status} check must have slack < -tolerance")
        if self.status == "improved" and self.reference is None:
            raise ValueError("an improved check requires the pre-trade reference value")
        if self.status == "improved":
            if self.stage != "planned":
                raise ValueError("an improved check is valid only at the planned stage")
            reference_slack = bound_slack(self.reference, self.lower, self.upper)
            if reference_slack >= -self.tolerance:
                raise ValueError("an improved check requires a previously violated bound")
            if self.slack <= reference_slack + self.tolerance:
                raise ValueError("an improved check must move closer to feasibility")

    @classmethod
    def from_bounds(
        cls,
        *,
        actual: float,
        lower: float | None,
        upper: float | None,
        tolerance: float,
        **fields: Any,
    ) -> ConstraintCheck:
        """Build a pass/fail check whose slack follows the contract definition."""

        slack = bound_slack(float(actual), lower, upper)
        return cls(
            actual=actual,
            lower=lower,
            upper=upper,
            tolerance=tolerance,
            slack=slack,
            status="pass" if slack >= -tolerance else "fail",
            **fields,
        )

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


MAX_CHECK_RECORD_BYTES = 64_000
PASSING_CHECKS_KEPT = 5


def constraint_check_record(
    checks: Iterable[ConstraintCheck],
    *,
    max_bytes: int = MAX_CHECK_RECORD_BYTES,
) -> dict[str, Any]:
    """Serialize one decision's checks within the portfolio-diagnostics byte bound.

    The record keeps every check when it fits.  Otherwise it keeps every check
    that did not pass (``fail``, ``improved``, ``not_evaluated``) plus, for each
    ``(layer, constraint_id, stage)``, the five passing checks with the smallest
    slack, and counts the passing checks it omitted.  Kept checks stay in their
    input order.  If the checks that must be kept do not fit by themselves, a
    ``ValueError`` is raised: evidence of a failure is never dropped.
    """

    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    items = list(checks)
    if not all(isinstance(check, ConstraintCheck) for check in items):
        raise TypeError("checks must be ConstraintCheck records")

    record: dict[str, Any] = {
        "checks": [check.to_dict() for check in items],
        "truncated": False,
        "omitted_passing_checks": 0,
        "omitted_by_constraint": [],
    }
    if _record_bytes(record) <= max_bytes:
        return record

    keep = {index for index, check in enumerate(items) if check.status != "pass"}
    passing: dict[tuple[str, str, str], list[int]] = {}
    for index, check in enumerate(items):
        if check.status == "pass":
            passing.setdefault((check.layer, check.constraint_id, check.stage), []).append(index)
    omitted: list[dict[str, Any]] = []
    for (layer, constraint_id, stage), indexes in sorted(passing.items()):
        ranked = sorted(indexes, key=lambda index: (items[index].slack, items[index].subject))
        keep.update(ranked[:PASSING_CHECKS_KEPT])
        dropped = len(ranked) - len(ranked[:PASSING_CHECKS_KEPT])
        if dropped:
            omitted.append(
                {"layer": layer, "constraint_id": constraint_id, "stage": stage, "omitted": dropped}
            )
    record = {
        "checks": [items[index].to_dict() for index in sorted(keep)],
        "truncated": True,
        "omitted_passing_checks": sum(item["omitted"] for item in omitted),
        "omitted_by_constraint": omitted,
    }
    size = _record_bytes(record)
    if size > max_bytes:
        raise ValueError(
            f"constraint checks that must be kept need {size} bytes, above the {max_bytes}-byte bound"
        )
    return record


# A passing check is "binding" when it lies within this distance of a bound.
BINDING_SLACK = 1e-4


def binding_checks(checks: Iterable[ConstraintCheck], *, limit: int = 20) -> list[dict[str, Any]]:
    """Passing checks within ``BINDING_SLACK`` of a bound, tightest first.

    These are the limits that shape an allocation: relaxing them could change
    the weights, while the other checks have room to spare.
    """

    binding = sorted(
        (
            check
            for check in checks
            if check.status == "pass" and check.slack is not None and check.slack <= BINDING_SLACK
        ),
        key=lambda check: (check.slack, check.layer, check.constraint_id, check.subject),
    )
    return [
        {
            "layer": check.layer,
            "constraint_id": check.constraint_id,
            "subject": check.subject,
            "slack": check.slack,
        }
        for check in binding[:limit]
    ]


def _record_bytes(value: Any) -> int:
    # Measured exactly as PortfolioDecision diagnostics are (model._json_copy),
    # so a record that fits here also fits when stored with a decision.
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")
    )


__all__ = [
    "BENCHMARK_SUM_TOLERANCE",
    "BINDING_SLACK",
    "CONSTRAINT_KINDS",
    "DEFAULT_TOLERANCE",
    "ERROR_CODES",
    "MAX_CHECK_RECORD_BYTES",
    "MAX_TOLERANCE",
    "PASSING_CHECKS_KEPT",
    "SCHEMA_VERSION",
    "UNCLASSIFIED_GROUP",
    "BenchmarkDeviationConstraint",
    "BenchmarkSnapshot",
    "ClassificationSnapshot",
    "ConstraintCheck",
    "GroupWeightConstraint",
    "PortfolioConstraint",
    "PortfolioConstraintData",
    "PortfolioConstraintError",
    "PortfolioConstraintSet",
    "RiskBudgetConstraint",
    "RiskModelEstimate",
    "RiskModelSpec",
    "binding_checks",
    "bound_slack",
    "canonical_json",
    "constraint_check_record",
    "constraint_data_from_frames",
    "estimate_risk_model",
    "estimate_risk_models",
    "returns_from_bars",
    "risk_model_covariance",
    "risk_model_covariances",
    "unclassified_symbols",
    "validate_constraint_data",
]
