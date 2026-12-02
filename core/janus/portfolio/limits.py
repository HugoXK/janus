"""Portfolio limit checks that reuse the model-risk threshold type (#65).

A limit is not a new concept: each one is a ``RiskThreshold`` from
``janus.forecast.risk`` with an actual reading next to it, so a reviewer sees
the same warn/fail arithmetic used for model monitoring. Nothing here raises on
a breach — the report says ``fail`` and the CLI turns that into an exit code.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from ..forecast.risk import InvalidRiskCard, RiskThreshold

WEIGHT_DECIMALS = 12
WARN_FRACTION = 0.8


class LimitError(ValueError):
    """A limit input or the sector mapping cannot be checked."""


@dataclass(frozen=True)
class PortfolioLimits:
    """Caps as fractions of NAV; the warn line sits at 80% of a cap."""

    max_position_weight: float
    max_sector_weight: float
    max_gross_exposure: float
    max_drawdown: float
    min_cash_weight: float

    def __post_init__(self) -> None:
        for field in (
            "max_position_weight",
            "max_sector_weight",
            "max_gross_exposure",
            "max_drawdown",
            "min_cash_weight",
        ):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise LimitError(f"{field} must be a number")
            number = float(value)
            if not math.isfinite(number):
                raise LimitError(f"{field} must be finite, got {value!r}")
            if number <= 0.0:
                raise LimitError(f"{field} must be positive, got {number!r}")
            object.__setattr__(self, field, number)
        if not 0.0 < self.min_cash_weight <= 1.0:
            raise LimitError(
                f"min_cash_weight must be in (0, 1], got {self.min_cash_weight!r}"
            )

    def to_dict(self) -> dict[str, float]:
        return {
            "max_position_weight": self.max_position_weight,
            "max_sector_weight": self.max_sector_weight,
            "max_gross_exposure": self.max_gross_exposure,
            "max_drawdown": self.max_drawdown,
            "min_cash_weight": self.min_cash_weight,
        }


@dataclass(frozen=True)
class LimitCheck:
    metric: str
    value: float
    threshold: RiskThreshold
    state: str


@dataclass(frozen=True)
class LimitReport:
    checks: tuple[LimitCheck, ...]

    @property
    def warnings(self) -> tuple[str, ...]:
        return tuple(check.metric for check in self.checks if check.state == "warn")

    @property
    def failures(self) -> tuple[str, ...]:
        return tuple(check.metric for check in self.checks if check.state == "fail")

    @property
    def ok(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [
                {
                    "metric": check.metric,
                    "value": check.value,
                    "threshold": check.threshold.to_dict(),
                    "state": check.state,
                }
                for check in sorted(self.checks, key=lambda item: item.metric)
            ],
            "warnings": list(self.warnings),
            "failures": list(self.failures),
        }


def _status(threshold: RiskThreshold, value: float) -> str:
    if threshold.direction == "higher_is_worse":
        if value >= threshold.fail:
            return "fail"
        if value >= threshold.warn:
            return "warn"
        return "ok"
    if value <= threshold.fail:
        return "fail"
    if value <= threshold.warn:
        return "warn"
    return "ok"


def _cap(metric: str, limit: float) -> RiskThreshold:
    return RiskThreshold(
        metric=metric,
        warn=round(limit * WARN_FRACTION, WEIGHT_DECIMALS),
        fail=limit,
        direction="higher_is_worse",
    )


def _floor(metric: str, limit: float) -> RiskThreshold:
    return RiskThreshold(
        metric=metric,
        warn=round(limit / WARN_FRACTION, WEIGHT_DECIMALS),
        fail=limit,
        direction="lower_is_worse",
    )


def check_limits(
    state: Any,
    limits: PortfolioLimits,
    *,
    sector_of: Mapping[str, str],
) -> LimitReport:
    """Check position, sector, exposure, drawdown and cash limits."""

    if not isinstance(limits, PortfolioLimits):
        raise LimitError("limits must be a PortfolioLimits instance")
    nav = float(getattr(state, "nav", 0.0))
    if not math.isfinite(nav) or nav <= 0.0:
        raise LimitError(f"state.nav must be positive, got {nav!r}")
    if not isinstance(sector_of, Mapping):
        raise LimitError("sector_of must be a mapping")

    weights: dict[str, float] = {}
    for symbol, position in getattr(state, "positions", {}).items():
        if position.quantity == 0:
            continue
        if symbol not in sector_of:
            raise LimitError(f"sector_of is missing a sector for {symbol}")
        sector = sector_of[symbol]
        if not isinstance(sector, str) or not sector.strip():
            raise LimitError(f"sector_of[{symbol}] must be a non-empty string")
        weights[symbol] = float(getattr(state, "weights", {}).get(symbol, 0.0))

    sector_weights: dict[str, float] = {}
    for symbol, weight in weights.items():
        sector = sector_of[symbol]
        sector_weights[sector] = round(
            sector_weights.get(sector, 0.0) + weight, WEIGHT_DECIMALS
        )

    readings = {
        "max_position_weight": max(weights.values(), default=0.0),
        "max_sector_weight": max(sector_weights.values(), default=0.0),
        "max_gross_exposure": round(sum(weights.values()), WEIGHT_DECIMALS),
        "max_drawdown": float(getattr(state, "drawdown", 0.0)),
        "min_cash_weight": round(float(getattr(state, "cash", 0.0)) / nav, WEIGHT_DECIMALS),
    }

    checks: list[LimitCheck] = []
    for metric, value in readings.items():
        try:
            if metric == "min_cash_weight":
                threshold = _floor(metric, getattr(limits, metric))
            else:
                threshold = _cap(metric, getattr(limits, metric))
        except InvalidRiskCard as exc:  # pragma: no cover - PortfolioLimits guards
            raise LimitError(str(exc)) from exc
        rounded = round(value, WEIGHT_DECIMALS)
        checks.append(
            LimitCheck(
                metric=metric,
                value=rounded,
                threshold=threshold,
                state=_status(threshold, rounded),
            )
        )
    return LimitReport(checks=tuple(sorted(checks, key=lambda item: item.metric)))
