"""Constrained research allocation: mean-variance and risk parity (#733).

The existing budget (`risk_budget`) spends a drawdown budget across Kelly-sized
names. This module answers the neighbouring question: given explicit expected
returns and a covariance, what weights satisfy position, sector, gross and
turnover constraints? The output is still a plan — there is no broker, no order
router, and no write path.

Constraints are enforced by projection and a violation that cannot be
projected (a sector cap smaller than zero, a gross cap below the already-held
book, a turnover cap with no feasible path) is a typed refusal. Weights are
rounded to 12 decimals before the digest, so the same inputs produce
byte-identical output and a reader can recompute the published hash.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import numpy as np
import pandas as pd

TRADING_DAYS = 252
WEIGHT_DECIMALS = 12
MAX_ITERATIONS = 2_000
TOLERANCE = 1e-12


class OptimizerError(ValueError):
    """Input the caller must fix (CLI exit 2)."""


class InfeasibleConstraints(OptimizerError):
    """The constraints cannot be satisfied by any non-negative weight vector."""


class InsufficientOptimizerHistory(OptimizerError):
    """Too few aligned price observations to estimate a covariance."""


@dataclass(frozen=True)
class Allocation:
    symbol: str
    weight: float
    expected_return: float
    risk_contribution: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "weight": self.weight,
            "expected_return": self.expected_return,
            "risk_contribution": self.risk_contribution,
        }


@dataclass(frozen=True)
class OptimizerReport:
    as_of: datetime
    objective: str
    symbols: tuple[str, ...]
    weights: tuple[Allocation, ...]
    expected_return: float
    volatility: float
    cash_weight: float
    turnover: float
    cost: float
    sector_weights: tuple[tuple[str, float], ...]
    status: str
    optimizer_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "objective": self.objective,
            "symbols": list(self.symbols),
            "weights": [item.to_dict() for item in self.weights],
            "expected_return": self.expected_return,
            "volatility": self.volatility,
            "cash_weight": self.cash_weight,
            "turnover": self.turnover,
            "cost": self.cost,
            "sector_weights": [
                {"sector": sector, "weight": weight}
                for sector, weight in self.sector_weights
            ],
            "status": self.status,
            "optimizer_hash": self.optimizer_hash,
        }


def _finite(value: float, label: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise OptimizerError(f"{label} must be finite, got {value!r}")
    return number


def covariance_from_prices(
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    window: int = TRADING_DAYS,
    min_observations: int = 60,
) -> tuple[pd.DataFrame, pd.Series]:
    """Annualized covariance and mean daily return from a wide close panel.

    Rows after ``as_of`` are dropped first; a column with fewer than
    ``min_observations`` aligned returns is refused rather than silently
    dropped, because dropping a name changes the book the caller asked for.
    """

    if not isinstance(as_of, datetime):
        raise OptimizerError("as_of must be a datetime")
    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise OptimizerError("as_of must be timezone-aware")
    if window < 2:
        raise OptimizerError("window must be at least 2")
    if min_observations < 2:
        raise OptimizerError("min_observations must be at least 2")

    frame = prices.copy()
    if not isinstance(frame.index, pd.DatetimeIndex):
        frame.index = pd.to_datetime(frame.index, utc=True)
    if frame.index.tz is None:
        frame.index = frame.index.tz_localize("UTC")
    else:
        frame.index = frame.index.tz_convert("UTC")
    frame = frame.sort_index()
    frame = frame[frame.index <= as_of.astimezone(timezone.utc)]
    if frame.empty:
        raise InsufficientOptimizerHistory(
            f"no prices at or before {as_of.isoformat()}"
        )
    returns = frame.astype(float).pct_change().dropna(how="any")
    if len(returns) < min_observations:
        raise InsufficientOptimizerHistory(
            f"need {min_observations} aligned returns, observed {len(returns)}"
        )
    returns = returns.tail(window)
    covariance = returns.cov() * TRADING_DAYS
    mean = returns.mean() * TRADING_DAYS
    if covariance.isna().any().any() or not np.isfinite(covariance.to_numpy()).all():
        raise InsufficientOptimizerHistory(
            "covariance contains a non-finite value; a flat or missing series "
            "cannot be optimized"
        )
    return covariance, mean


def _project(
    weights: np.ndarray,
    *,
    max_weight: float,
    gross: float,
    sector_of: Mapping[str, str],
    symbols: tuple[str, ...],
    sector_max: Mapping[str, float],
) -> np.ndarray:
    """Project onto the box, sector and gross constraints by scaling down.

    Scaling a feasible non-negative vector down never violates a cap, so the
    loop converges. A sector cap that is still violated after the weights reach
    zero is impossible and is raised before any output is produced.
    """

    projected = np.clip(weights, 0.0, max_weight)
    for _ in range(256):
        changed = False
        for sector, cap in sector_max.items():
            members = [index for index, symbol in enumerate(symbols) if sector_of.get(symbol, "") == sector]
            if not members:
                continue
            total = float(projected[members].sum())
            if total > cap + TOLERANCE:
                if cap <= 0.0:
                    raise InfeasibleConstraints(
                        f"sector {sector!r} has a zero cap but a positive allocation"
                    )
                projected[members] *= cap / total
                changed = True
                if float(projected[members].sum()) > cap + 1e-9:
                    raise InfeasibleConstraints(
                        f"sector {sector!r} cap {cap} cannot be met at these weights"
                    )
        total = float(projected.sum())
        if total > gross + TOLERANCE:
            if gross <= 0.0:
                raise InfeasibleConstraints(
                    f"gross cap {gross} leaves no room for a positive allocation"
                )
            projected *= gross / total
            changed = True
        if not changed:
            return projected
    raise InfeasibleConstraints("constraints did not converge to a feasible projection")


def _turnover(weights: np.ndarray, current: np.ndarray) -> tuple[float, float]:
    """Traded notional and the one-way turnover ``0.5 * Σ|w - w₀|``."""

    traded = float(np.abs(weights - current).sum())
    return traded, 0.5 * traded


def _fit_turnover_cap(
    weights: np.ndarray,
    current: np.ndarray,
    *,
    cap: float,
    max_weight: float,
    gross: float,
    sector_of: Mapping[str, str],
    symbols: tuple[str, ...],
    sector_max: Mapping[str, float],
) -> np.ndarray:
    """Shrink the move toward the current book until the cap holds.

    Interpolating and then re-projecting is not enough: the box clip can push a
    held name back under ``max_weight``, which *adds* distance from the current
    book, so the realised turnover can end up above the cap the caller set. The
    largest feasible step towards the optimised weights is found by bisection on
    the weights that projection actually returns, and a book that already needs
    more turnover than the cap allows (a held name above the box, a gross book
    over the cap) is refused by name instead of reported as ``status=ok``.
    """

    def candidate(alpha: float) -> tuple[np.ndarray, float]:
        projected = _project(
            current + alpha * (weights - current),
            max_weight=max_weight,
            gross=gross,
            sector_of=sector_of,
            symbols=symbols,
            sector_max=sector_max,
        )
        return projected, _turnover(projected, current)[1]

    best_weights, best_turnover = candidate(0.0)
    if best_turnover > cap + TOLERANCE:
        raise InfeasibleConstraints(
            f"turnover cap {cap} cannot be met: the current book already needs "
            f"turnover {best_turnover} once the position, gross and sector caps "
            "are applied"
        )
    if _turnover(weights, current)[1] <= cap + TOLERANCE:
        return weights
    low, high = 0.0, 1.0
    for _ in range(80):
        middle = 0.5 * (low + high)
        projected, realised = candidate(middle)
        if realised <= cap + TOLERANCE:
            low, best_weights, best_turnover = middle, projected, realised
        else:
            high = middle
    return best_weights


def _mean_variance(
    mu: np.ndarray, covariance: np.ndarray, risk_aversion: float
) -> np.ndarray:
    """Ascend ``mu·w - λ/2 wᵀΣw`` with a safe deterministic step."""

    largest = float(np.linalg.eigvalsh(covariance).max())
    step = 1.0 / max(1.0, risk_aversion * max(largest, 1e-12))
    weights = np.zeros_like(mu)
    for _ in range(MAX_ITERATIONS):
        gradient = mu - risk_aversion * (covariance @ weights)
        updated = weights + step * gradient
        if np.max(np.abs(updated - weights)) < TOLERANCE:
            return updated
        weights = updated
    return weights


def _risk_parity(covariance: np.ndarray) -> np.ndarray:
    """Equal risk contribution by the fixed-point iteration, no solver dependency."""

    diagonal = np.diag(covariance)
    if np.any(diagonal <= 0):
        raise OptimizerError("risk parity needs a positive variance for every name")
    weights = 1.0 / np.sqrt(diagonal)
    weights = weights / weights.sum()
    for _ in range(MAX_ITERATIONS):
        marginal = covariance @ weights
        contributions = weights * marginal
        total = float(weights @ marginal)
        if total <= 0:
            raise OptimizerError("risk parity produced a non-positive portfolio variance")
        target = total / len(weights)
        updated = weights * np.sqrt(target / np.maximum(contributions, 1e-18))
        updated = updated / updated.sum()
        if np.max(np.abs(updated - weights)) < TOLERANCE:
            return updated
        weights = updated
    return weights


def _canonical(value: float) -> float:
    return round(float(value), WEIGHT_DECIMALS) + 0.0


def optimize(
    covariance: pd.DataFrame,
    expected_returns: Mapping[str, float],
    *,
    as_of: datetime,
    objective: str = "mean-variance",
    risk_aversion: float = 1.0,
    max_weight: float = 0.10,
    gross: float = 0.95,
    sector_of: Optional[Mapping[str, str]] = None,
    sector_max: Optional[Mapping[str, float]] = None,
    current_weights: Optional[Mapping[str, float]] = None,
    max_turnover: Optional[float] = None,
    cost_bps: float = 0.0,
) -> OptimizerReport:
    """Allocate a book under explicit constraints.

    ``expected_returns`` is the caller's annualized view, keyed by every symbol
    in ``covariance``. ``gross`` is the maximum invested share; the remainder is
    cash. ``sector_max`` is a cap on each named sector's gross weight.
    ``max_turnover`` limits the one-way turnover ``0.5 * Σ|w - w₀|``, and
    ``cost_bps`` prices the traded notional ``Σ|w - w₀|``. A cap no book can
    satisfy while keeping the position, gross and sector caps is an
    ``InfeasibleConstraints`` refusal, never a report whose ``turnover`` exceeds
    the cap. ``current_weights`` must name only symbols in ``covariance``: a
    held name with no price cannot be valued or traded here, so it is refused
    rather than dropped, which would understate turnover, cost and cash.
    """

    if objective not in ("mean-variance", "risk-parity"):
        raise OptimizerError(
            f"objective must be mean-variance or risk-parity, got {objective!r}"
        )
    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise OptimizerError("as_of must be timezone-aware")
    max_weight = _finite(max_weight, "max_weight")
    gross = _finite(gross, "gross")
    risk_aversion = _finite(risk_aversion, "risk_aversion")
    cost_bps = _finite(cost_bps, "cost_bps")
    if not 0.0 < max_weight <= 1.0:
        raise OptimizerError("max_weight must be in (0, 1]")
    if not 0.0 < gross <= 1.0:
        raise OptimizerError("gross must be in (0, 1]")
    if risk_aversion <= 0.0:
        raise OptimizerError("risk_aversion must be positive")
    if cost_bps < 0.0:
        raise OptimizerError("cost_bps must be non-negative")
    if max_turnover is not None:
        max_turnover = _finite(max_turnover, "max_turnover")
        if not 0.0 <= max_turnover <= 1.0:
            raise OptimizerError("max_turnover must be in [0, 1]")

    symbols = tuple(str(symbol) for symbol in covariance.index)
    if not symbols:
        raise OptimizerError("covariance has no symbols")
    if covariance.isna().any().any():
        raise OptimizerError("covariance contains NaN")
    matrix = covariance.to_numpy(dtype=float)
    if not np.isfinite(matrix).all():
        raise OptimizerError("covariance contains a non-finite value")
    if np.max(np.abs(matrix - matrix.T)) > 1e-9:
        raise OptimizerError("covariance is not symmetric")

    missing = [symbol for symbol in symbols if symbol not in expected_returns]
    if missing:
        raise OptimizerError("expected_returns missing: " + ", ".join(sorted(missing)))
    mu = np.asarray([_finite(expected_returns[symbol], f"expected_returns[{symbol}]") for symbol in symbols])
    sectors = dict(sector_of or {})
    caps = {str(key): _finite(value, f"sector_max[{key}]") for key, value in (sector_max or {}).items()}
    if any(value < 0.0 for value in caps.values()):
        raise OptimizerError("sector_max must be non-negative")
    current = np.zeros(len(symbols))
    if current_weights is not None:
        known = set(symbols)
        outside = sorted(
            str(symbol)
            for symbol, value in current_weights.items()
            if str(symbol) not in known
            and _finite(value, f"current_weights[{symbol}]") != 0.0
        )
        if outside:
            # A held name with no price in the panel cannot be valued, traded or
            # capped here; skipping it would understate turnover, cost and cash.
            raise OptimizerError(
                "current_weights names outside the covariance panel: "
                + ", ".join(outside)
            )
        for index, symbol in enumerate(symbols):
            value = float(current_weights.get(symbol, 0.0))
            if value < 0.0 or not math.isfinite(value):
                raise OptimizerError(f"current_weights[{symbol}] must be non-negative and finite")
            current[index] = value

    if objective == "risk-parity":
        raw = _risk_parity(matrix)
    else:
        raw = _mean_variance(mu, matrix, risk_aversion)
    weights = _project(
        raw,
        max_weight=max_weight,
        gross=gross,
        sector_of=sectors,
        symbols=symbols,
        sector_max=caps,
    )

    traded, turnover = _turnover(weights, current)
    if max_turnover is not None and turnover > max_turnover + TOLERANCE:
        weights = _fit_turnover_cap(
            weights,
            current,
            cap=max_turnover,
            max_weight=max_weight,
            gross=gross,
            sector_of=sectors,
            symbols=symbols,
            sector_max=caps,
        )
    traded, turnover = _turnover(weights, current)
    cost = traded * cost_bps / 10_000.0

    rounded = np.asarray([_canonical(value) for value in weights])
    # The rounded vector is what the digest covers; the constraints were checked
    # on the unrounded one, and 12 decimals is below any reported weight.
    total = float(rounded.sum())
    cash = _canonical(max(0.0, 1.0 - total))
    expected = float(rounded @ mu)
    variance = float(rounded @ matrix @ rounded)
    volatility = math.sqrt(max(variance, 0.0))
    marginal = matrix @ rounded
    contributions = rounded * marginal
    allocations = tuple(
        Allocation(
            symbol=symbol,
            weight=float(rounded[index]),
            expected_return=float(mu[index]),
            risk_contribution=float(contributions[index]),
        )
        for index, symbol in enumerate(symbols)
    )
    sector_weights = []
    for sector in sorted({sectors.get(symbol, "") for symbol in symbols}):
        if sector == "":
            continue
        sector_weights.append(
            (
                sector,
                _canonical(
                    sum(
                        rounded[index]
                        for index, symbol in enumerate(symbols)
                        if sectors.get(symbol, "") == sector
                    )
                ),
            )
        )
    report = OptimizerReport(
        as_of=as_of,
        objective=objective,
        symbols=symbols,
        weights=allocations,
        expected_return=_canonical(expected),
        volatility=_canonical(volatility),
        cash_weight=cash,
        turnover=_canonical(turnover),
        cost=_canonical(cost),
        sector_weights=tuple(sector_weights),
        status="ok" if total > 0 else "zero_allocation",
    )
    payload = report.to_dict()
    payload.pop("optimizer_hash")
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return OptimizerReport(**{**report.__dict__, "optimizer_hash": digest})


def digest_payload(report: OptimizerReport) -> dict[str, Any]:
    """The published payload without its own hash."""

    payload = report.to_dict()
    payload.pop("optimizer_hash")
    return payload
