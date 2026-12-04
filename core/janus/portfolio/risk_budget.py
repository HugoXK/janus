"""Book-level risk budget: Kelly weights, covariance drag, drawdown scaling.

`#65` sizes one name at a time (`portfolio.sizing.size_position`): every name
gets its own slice of the budget and nobody looks at what the names do
together. This module spends the drawdown budget as one scarce resource across
the whole book: the same probabilities and the same price panel produce the
portfolio volatility first, then a parametric drawdown proxy is pushed back
inside the budget, and every name is reported with its weight and its share of
the risk.

It is a research output. It does not place orders, it does not speak to a
broker, and an input probability is not a return forecast.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import pandas as pd

from .sizing import size_position

#: Trading days in a year, the same constant the liquidity profile uses.
TRADING_DAYS = 252
#: Bars used for the advance/decline volume average, matching `LiquidityConfig`.
ADV_WINDOW = 20


class BudgetInputError(ValueError):
    """Input that cannot produce an honest budget: bad parameter or bad panel."""


class InsufficientHistory(BudgetInputError):
    """Too few observations to estimate a covariance for a symbol."""


@dataclass(frozen=True)
class NameBudget:
    """One name's share of the book, with the inputs that produced it."""

    symbol: str
    probability: float
    price: float
    weight: float
    notional: float
    shares: int
    risk_contribution: float
    adv_usd: Optional[float]
    capacity_weight: Optional[float]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "probability": self.probability,
            "price": self.price,
            "weight": self.weight,
            "notional": self.notional,
            "shares": self.shares,
            "risk_contribution": self.risk_contribution,
            "adv_usd": self.adv_usd,
            "capacity_weight": self.capacity_weight,
            "status": self.status,
        }


@dataclass(frozen=True)
class BudgetReport:
    """The whole book's budget: weights, risk, and why the scale is what it is."""

    as_of: datetime
    equity: float
    drawdown_budget: float
    horizon_days: int
    confidence: float
    z_score: float
    window: int
    observations: int
    sigma_p: float
    drawdown_proxy: float
    scale: float
    cash_weight: float
    max_contribution: float
    status: str
    names: tuple[NameBudget, ...]
    budget_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "equity": self.equity,
            "drawdown_budget": self.drawdown_budget,
            "horizon_days": self.horizon_days,
            "confidence": self.confidence,
            "z_score": self.z_score,
            "window": self.window,
            "observations": self.observations,
            "sigma_p": self.sigma_p,
            "drawdown_proxy": self.drawdown_proxy,
            "scale": self.scale,
            "cash_weight": self.cash_weight,
            "max_contribution": self.max_contribution,
            "status": self.status,
            "names": [name.to_dict() for name in self.names],
            "budget_hash": self.budget_hash,
        }


def _aware(value: datetime) -> pd.Timestamp:
    if not isinstance(value, datetime):
        raise BudgetInputError("as_of must be a datetime")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise BudgetInputError("as_of must be timezone-aware")
    return pd.Timestamp(value.astimezone(timezone.utc).replace(tzinfo=None))


def _prepare(prices: pd.DataFrame, volumes: Optional[pd.DataFrame]) -> tuple[pd.DataFrame, Optional[pd.DataFrame]]:
    if not isinstance(prices, pd.DataFrame) or prices.empty:
        raise BudgetInputError("prices must be a non-empty DataFrame")
    if not isinstance(prices.index, pd.DatetimeIndex):
        raise BudgetInputError("prices index must be a DatetimeIndex")

    frame = prices.copy()
    if frame.index.tz is not None:
        frame.index = frame.index.tz_convert("UTC").tz_localize(None)
    frame = frame.sort_index()
    if frame.columns.has_duplicates:
        raise BudgetInputError("prices must not repeat a symbol column")
    frame = frame.apply(pd.to_numeric, errors="coerce")

    volume_frame: Optional[pd.DataFrame] = None
    if volumes is not None:
        if not isinstance(volumes, pd.DataFrame) or volumes.empty:
            raise BudgetInputError("volumes must be a non-empty DataFrame")
        volume_frame = volumes.copy()
        if volume_frame.index.tz is not None:
            volume_frame.index = volume_frame.index.tz_convert("UTC").tz_localize(None)
        volume_frame = volume_frame.sort_index().apply(pd.to_numeric, errors="coerce")
        missing = [column for column in frame.columns if column not in volume_frame.columns]
        if missing:
            raise BudgetInputError(
                "volumes is missing symbol(s): " + ", ".join(missing)
            )
    return frame, volume_frame


def _returns(close: pd.Series, *, window: int) -> pd.Series:
    series = close.dropna()
    changes = series.pct_change().dropna()
    return changes.tail(window)


def _adv(close: pd.Series, volume: pd.Series, *, window: int = ADV_WINDOW) -> Optional[float]:
    dollar = (close * volume).dropna()
    if dollar.empty:
        return None
    return float(dollar.tail(window).mean())


def risk_budget(
    forecasts: Mapping[str, float],
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    equity: float,
    drawdown_budget: float,
    horizon_days: int = 20,
    confidence: float = 0.95,
    budget_weight: float = 0.25,
    max_weight: float = 0.10,
    participation_rate: float = 0.10,
    min_notional: float = 0.0,
    volumes: Optional[pd.DataFrame] = None,
    window: int = TRADING_DAYS,
    min_observations: int = 60,
) -> BudgetReport:
    """Spend one drawdown budget across a whole book of names.

    ``dd = z(confidence) * sigma_p * sqrt(horizon_days)`` is a parametric proxy,
    not a historical path: it says how much the book can lose over the horizon
    at the stated confidence if returns stay in the estimated regime. When the
    proxy exceeds ``drawdown_budget`` every weight is scaled by
    ``drawdown_budget / dd`` and the scale is reported; it is never above 1.
    """

    stamp = _aware(as_of)
    if not forecasts:
        raise BudgetInputError("forecasts must name at least one symbol")
    if not math.isfinite(equity) or equity <= 0:
        raise BudgetInputError("equity must be a positive finite number")
    if not 0 < drawdown_budget <= 1:
        raise BudgetInputError("drawdown_budget must be in (0, 1]")
    if not 0 < confidence < 1:
        raise BudgetInputError("confidence must be in (0, 1)")
    if horizon_days < 1:
        raise BudgetInputError("horizon_days must be at least 1")
    if not 0 < max_weight <= 1:
        raise BudgetInputError("max_weight must be in (0, 1]")
    if not 0 <= min_notional:
        raise BudgetInputError("min_notional must not be negative")
    if window < min_observations or min_observations < 2:
        raise BudgetInputError("window must be at least min_observations >= 2")

    close, volume = _prepare(prices, volumes)
    # The panel is the caller's; `as_of` is the only clock. A bar after it is
    # dropped before anything is estimated, so a future spike cannot move a
    # weight, and the report says so by construction.
    close = close.loc[close.index <= stamp]
    if volume is not None:
        volume = volume.loc[volume.index <= stamp]
    if close.empty:
        raise BudgetInputError(
            f"no bars at or before {as_of.isoformat()}; the panel starts at "
            f"{prices.index[0].isoformat()}"
        )

    symbols = list(forecasts)
    missing = [symbol for symbol in symbols if symbol not in close.columns]
    if missing:
        raise BudgetInputError(
            "prices is missing symbol(s): " + ", ".join(sorted(missing))
        )

    returns: dict[str, pd.Series] = {}
    prices_at: dict[str, float] = {}
    advs: dict[str, Optional[float]] = {}
    for symbol in symbols:
        column = close[symbol].dropna()
        if column.empty:
            raise BudgetInputError(f"no bar for {symbol} at or before {as_of.isoformat()}")
        history = _returns(column, window=window)
        if len(history) < min_observations:
            raise InsufficientHistory(
                f"{symbol} has {len(history)} return observations before "
                f"{as_of.isoformat()}, fewer than the {min_observations} a "
                "covariance needs"
            )
        if float(history.std()) == 0.0:
            raise InsufficientHistory(
                f"{symbol} is flat across its last {len(history)} sessions; a "
                "zero-variance asset cannot carry a risk contribution"
            )
        returns[symbol] = history
        prices_at[symbol] = float(column.iloc[-1])
        advs[symbol] = None
        if volume is not None and symbol in volume.columns:
            advs[symbol] = _adv(column, volume[symbol], window=ADV_WINDOW)

    aligned = pd.DataFrame(returns).dropna()
    observations = int(len(aligned))
    if observations < min_observations:
        raise InsufficientHistory(
            "the symbols do not share "
            f"{min_observations} sessions (aligned observations: {observations})"
        )
    covariance = aligned.cov()

    raw_weights: dict[str, float] = {}
    name_status: dict[str, str] = {}
    for symbol in symbols:
        sized = size_position(
            probability=float(forecasts[symbol]),
            price=prices_at[symbol],
            payoff_ratio=1.0,
            budget_weight=budget_weight,
            max_weight=max_weight,
            equity=equity,
            adv_usd=advs[symbol],
            participation_rate=participation_rate if advs[symbol] is not None else None,
            min_notional=min_notional,
        )
        # `size_position` reports the Kelly/max-weight target and clamps only
        # the *shares* to the participation notional, so the weight itself has
        # to be clamped here for the covariance to see the capped book.
        target = sized.target_weight
        capacity: Optional[float] = None
        if advs[symbol] is not None:
            capacity = participation_rate * advs[symbol] / equity
            target = min(target, capacity)
        raw_weights[symbol] = target
        if sized.below_min_notional:
            name_status[symbol] = "below_min_notional"
        elif capacity is not None and sized.target_weight > capacity:
            name_status[symbol] = "capacity_capped"
        elif sized.target_weight == 0.0:
            name_status[symbol] = "zero_edge"
        else:
            name_status[symbol] = "ok"

    weights = pd.Series(raw_weights, dtype="float64").reindex(symbols)
    block = covariance.loc[symbols, symbols]
    variance = float(weights @ block @ weights)
    sigma_p = math.sqrt(max(variance, 0.0))

    z_score = statistics.NormalDist().inv_cdf(confidence)
    drawdown = z_score * sigma_p * math.sqrt(horizon_days)
    if drawdown > drawdown_budget and drawdown > 0.0:
        scale = drawdown_budget / drawdown
    else:
        scale = 1.0
    scaled = weights * scale

    if variance > 0.0:
        contributions = (scaled * (block @ scaled)) / (variance * scale * scale)
        contributions = contributions.fillna(0.0)
    else:  # pragma: no cover - a flat book has no risk to share
        contributions = pd.Series(0.0, index=symbols)

    total_weight = float(scaled.sum())
    names: list[NameBudget] = []
    for symbol in symbols:
        weight = float(scaled[symbol])
        price = prices_at[symbol]
        notional = weight * equity
        shares = int(notional // price) if price > 0 else 0
        if name_status[symbol] == "ok" and weight > 0:
            cap = (
                None
                if advs[symbol] is None
                else participation_rate * advs[symbol] / equity
            )
            if cap is not None and weight >= cap - 1e-12:
                name_status[symbol] = "capacity_capped"
        names.append(
            NameBudget(
                symbol=symbol,
                probability=float(forecasts[symbol]),
                price=price,
                weight=weight,
                notional=notional,
                shares=shares,
                risk_contribution=float(contributions[symbol]),
                adv_usd=advs[symbol],
                capacity_weight=(
                    None if advs[symbol] is None else participation_rate * advs[symbol] / equity
                ),
                status=name_status[symbol],
            )
        )

    max_contribution = max((name.risk_contribution for name in names), default=0.0)
    statuses = {name.status for name in names}
    if total_weight == 0.0:
        status = "zero_edge"
    elif scale < 1.0:
        status = "drawdown_scaled"
    elif max_contribution > 0.5:
        status = "concentration"
    elif "capacity_capped" in statuses:
        status = "capacity_capped"
    else:
        status = "ok"

    report = BudgetReport(
        as_of=stamp.to_pydatetime().replace(tzinfo=timezone.utc),
        equity=float(equity),
        drawdown_budget=float(drawdown_budget),
        horizon_days=int(horizon_days),
        confidence=float(confidence),
        z_score=z_score,
        window=int(window),
        observations=observations,
        sigma_p=sigma_p,
        drawdown_proxy=drawdown,
        scale=scale,
        cash_weight=max(0.0, 1.0 - total_weight),
        max_contribution=max_contribution,
        status=status,
        names=tuple(names),
    )
    payload = report.to_dict()
    payload.pop("budget_hash")
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return BudgetReport(**{**report.__dict__, "budget_hash": digest})
