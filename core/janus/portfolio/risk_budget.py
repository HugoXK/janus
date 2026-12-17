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
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Optional

import numpy as np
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
class SectorWeight:
    """One sector's share of the returned book."""

    sector: str
    weight: float

    def to_dict(self) -> dict[str, Any]:
        return {"sector": self.sector, "weight": self.weight}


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
    shrinkage_applied: float = 0.0
    sector_weights: tuple[SectorWeight, ...] = ()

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
            "shrinkage_applied": self.shrinkage_applied,
            "sector_weights": [item.to_dict() for item in self.sector_weights],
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


def _ledoit_wolf_intensity(
    returns: pd.DataFrame, covariance: pd.DataFrame
) -> float:
    """Ledoit & Wolf (2004) constant-correlation optimal shrinkage intensity.

    Statistics on the aligned return window (``T`` observations, columns
    demeaned; ``n = T - 1`` is the effective sample size and matches
    ``DataFrame.cov()``'s ``ddof=1``):

    * ``S = (1/n) Y'Y`` is the sample covariance, ``s_ij`` its entries,
      ``sigma_i = sqrt(s_ii)`` and ``r_ij = s_ij / (sigma_i sigma_j)``.
    * ``rho_bar`` is the mean off-diagonal sample correlation over the names
      with ``s_ii > 0``; the target is ``F_ii = s_ii`` and
      ``F_ij = rho_bar sigma_i sigma_j`` for ``i != j``.
    * With ``M = (1/n) (Y*Y)'(Y*Y)``, ``pi_hat_ij = M_ij - s_ij^2`` and
      ``pi_hat = sum_ij pi_hat_ij``.
    * With ``theta_hat_ij = (1/n) sum_t y_it^3 y_jt - s_ii s_ij`` for
      ``i != j``, ``rho_hat = sum_i pi_hat_ii
      + rho_bar sum_{i != j} (sigma_j / sigma_i) theta_hat_ij``.
    * ``gamma_hat = sum_ij (f_ij - s_ij)^2`` and
      ``kappa_hat = (pi_hat - rho_hat) / gamma_hat``.
    * ``lambda* = clip(kappa_hat / n, 0, 1)``.

    Degenerate cases return ``0.0`` (identical to ``shrinkage=0.0``, no NaN):
    fewer than three moving names (for one or two names the constant
    correlation target equals the sample covariance), ``gamma_hat <= 0`` or a
    non-finite ratio.
    """

    symbols = [
        symbol
        for symbol in covariance.index
        if float(covariance.at[symbol, symbol]) > 0.0
    ]
    if len(symbols) < 3 or returns is None or len(returns) < 2:
        return 0.0
    if any(symbol not in returns.columns for symbol in symbols):
        return 0.0
    count = len(symbols)
    sample_size = len(returns) - 1
    values = returns[symbols].to_numpy(dtype="float64")
    values = values - values.mean(axis=0)
    sample = covariance.loc[symbols, symbols].to_numpy(dtype="float64")
    variance = np.diag(sample)
    sqrtvar = np.sqrt(variance)
    correlation = sample / np.outer(sqrtvar, sqrtvar)
    np.fill_diagonal(correlation, 0.0)
    rho_bar = float(correlation.sum() / (count * (count - 1)))
    target = rho_bar * np.outer(sqrtvar, sqrtvar)
    np.fill_diagonal(target, variance)
    gamma_hat = float(np.sum((sample - target) ** 2))
    if not math.isfinite(gamma_hat) or gamma_hat <= 0.0:
        return 0.0
    squared = values * values
    sample2 = (squared.T @ squared) / sample_size
    pi_matrix = sample2 - sample * sample
    pi_hat = float(np.sum(pi_matrix))
    rho_diag = float(np.trace(pi_matrix))
    theta = ((values**3).T @ values) / sample_size - variance[:, None] * sample
    np.fill_diagonal(theta, 0.0)
    weights = (1.0 / sqrtvar)[:, None] * sqrtvar[None, :]
    rho_hat = rho_diag + rho_bar * float(np.sum(weights * theta))
    kappa_hat = (pi_hat - rho_hat) / gamma_hat
    lam = kappa_hat / sample_size
    if not math.isfinite(lam):
        return 0.0
    return float(min(1.0, max(0.0, lam)))


def _shrink_covariance(
    covariance: pd.DataFrame,
    *,
    shrinkage: float | Literal["auto"],
    returns: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Pull the covariance toward the constant-correlation matrix.

    ``Σ̂ = (1-λ)Σ + λF`` with ``F_ij = σ_i σ_j ρ̄`` and ``F_ii = σ_i²``, where
    ``ρ̄`` is the mean off-diagonal sample correlation. ``λ = 0`` returns the
    input unchanged (the caller's numbers must not move), ``λ = 1`` replaces
    every off-diagonal correlation with the average one. ``shrinkage="auto"``
    fits λ on the same aligned ``returns`` window with
    :func:`_ledoit_wolf_intensity` (the exact statistics, T/ddof convention and
    degenerate cases are documented there); ``returns`` is required for
    ``"auto"``.

    A name that is flat over the *aligned* window has no measurable
    correlation. Dividing by its zero volatility would put NaN in every entry
    of ``Σ̂`` — and ``sigma_p = nan`` with ``status=ok`` is a report that lies —
    so its row and column are defined to be zero and ``ρ̄`` is taken over the
    names that actually move.
    """

    if isinstance(shrinkage, str):
        if shrinkage != "auto":
            raise BudgetInputError(
                "shrinkage must be a number in [0, 1] or 'auto', "
                f"got {shrinkage!r}"
            )
        if returns is None:
            raise BudgetInputError("shrinkage='auto' needs the aligned returns")
        lam = _ledoit_wolf_intensity(returns, covariance)
    else:
        lam = float(shrinkage)
    if lam == 0.0:
        return covariance

    symbols = list(covariance.index)
    if len(symbols) < 2:  # a one-name book has no correlation to shrink toward
        return covariance

    sigma = pd.Series(
        {
            symbol: math.sqrt(max(float(covariance.at[symbol, symbol]), 0.0))
            for symbol in symbols
        }
    )
    moving = [symbol for symbol in symbols if sigma.at[symbol] > 0.0]

    correlation = pd.DataFrame(0.0, index=symbols, columns=symbols, dtype="float64")
    for symbol in moving:
        correlation.at[symbol, symbol] = 1.0
    rho_bar = 0.0
    if len(moving) >= 2:
        block = covariance.loc[moving, moving]
        sub = block.div(sigma[moving], axis=0).div(sigma[moving], axis=1)
        correlation.loc[moving, moving] = sub
        moving_count = len(moving)
        diagonal = math.fsum(float(sub.at[symbol, symbol]) for symbol in moving)
        rho_bar = (
            float(sub.to_numpy().sum()) - diagonal
        ) / (moving_count * (moving_count - 1))

    target = pd.DataFrame(rho_bar, index=symbols, columns=symbols, dtype="float64")
    for symbol in symbols:
        target.at[symbol, symbol] = 1.0 if symbol in moving else 0.0
    shrunk = (1.0 - lam) * correlation + lam * target
    return shrunk.mul(sigma, axis=0).mul(sigma, axis=1)


def budget_payload(report: BudgetReport) -> dict[str, Any]:
    """The exact bytes the digest covers — and the shape `--json` publishes.

    `to_dict()` always carries every key so a reader can see the defaults; the
    digest drops `budget_hash` and the two keys a caller who did not ask for
    them never influenced, which is what keeps a default report hashing exactly
    as slice 1 did. Publishing this dict (plus the hash) means a reader can
    verify the report by hashing what it was given, with no second rule to
    learn — `docs/PORTFOLIO.md` says so and the tests pin it.
    """

    payload = report.to_dict()
    payload.pop("budget_hash")
    if not report.shrinkage_applied:
        payload.pop("shrinkage_applied")
    if not report.sector_weights:
        payload.pop("sector_weights")
    return payload


def budget_digest(payload: Mapping[str, Any]) -> str:
    """sha256 over the canonical form of a payload — the one verification rule.

    The ledger slice (`#452`) publishes a payload with one extra top-level key,
    and that key is inside the digest, so the rule cannot live only inside
    `risk_budget`: a caller holding the printed payload must be able to recompute
    the hash without knowing which keys were "module" keys.
    """

    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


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
    shrinkage: float | Literal["auto"] = 0.0,
    sector_of: Optional[Mapping[str, str]] = None,
) -> BudgetReport:
    """Spend one drawdown budget across a whole book of names.

    ``dd = z(confidence) * sigma_p * sqrt(horizon_days)`` is a parametric proxy,
    not a historical path: it says how much the book can lose over the horizon
    at the stated confidence if returns stay in the estimated regime. When the
    proxy exceeds ``drawdown_budget`` every weight is scaled by
    ``drawdown_budget / dd`` and the scale is reported; it is never above 1.

    ``sigma_p`` and ``dd`` are measured on the gross-scaled book (the weights
    divided by the gross when it exceeds 1) and before ``scale``. ``scale``
    maps that book to the weights the report returns, so the reported
    volatility is the budget arithmetic that chose the scale, not the
    volatility of the final scaled book.

    ``shrinkage`` is a caller's ``λ`` in ``[0, 1]`` or ``"auto"`` for the
    Ledoit & Wolf (2004) constant-correlation fit on the same aligned return
    window; the fitted value is what ``shrinkage_applied`` and the report hash
    carry.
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
    if float(horizon_days) != int(horizon_days):
        raise BudgetInputError(
            "horizon_days must be a whole number of sessions, "
            f"got {horizon_days!r}"
        )
    if not 0 < max_weight <= 1:
        raise BudgetInputError("max_weight must be in (0, 1]")
    if not 0 <= min_notional:
        raise BudgetInputError("min_notional must not be negative")
    if window < min_observations or min_observations < 2:
        raise BudgetInputError("window must be at least min_observations >= 2")
    if isinstance(shrinkage, str):
        if shrinkage != "auto":
            raise BudgetInputError(
                "shrinkage must be a number in [0, 1] or 'auto', "
                f"got {shrinkage!r}"
            )
    elif isinstance(shrinkage, bool) or not isinstance(shrinkage, (int, float)):
        raise BudgetInputError(
            "shrinkage must be a number in [0, 1] or 'auto', "
            f"got {shrinkage!r}"
        )
    elif not 0.0 <= shrinkage <= 1.0:
        raise BudgetInputError(
            f"shrinkage must be in [0, 1] or 'auto', got {shrinkage!r}"
        )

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
    if sector_of is not None:
        if not isinstance(sector_of, Mapping):
            raise BudgetInputError("sector_of must be a mapping")
        absent = [symbol for symbol in symbols if symbol not in sector_of]
        if absent:
            raise BudgetInputError(
                "sector_of is missing a sector for " + ", ".join(sorted(absent))
            )
        extra = [symbol for symbol in sector_of if symbol not in symbols]
        if extra:
            raise BudgetInputError(
                "sector_of names symbol(s) not in the book: "
                + ", ".join(sorted(extra))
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
    if shrinkage == "auto":
        applied_shrinkage = _ledoit_wolf_intensity(aligned, covariance)
    else:
        applied_shrinkage = float(shrinkage)
    covariance = _shrink_covariance(covariance, shrinkage=applied_shrinkage)
    flat_names = [
        symbol for symbol in symbols if float(covariance.at[symbol, symbol]) == 0.0
    ]

    raw_weights: dict[str, float] = {}
    name_status: dict[str, str] = {}
    for symbol in symbols:
        adv = advs[symbol]
        sized = size_position(
            probability=float(forecasts[symbol]),
            price=prices_at[symbol],
            payoff_ratio=1.0,
            budget_weight=budget_weight,
            max_weight=max_weight,
            equity=equity,
            adv_usd=adv,
            participation_rate=participation_rate if adv is not None else None,
            min_notional=min_notional,
        )
        # `size_position` reports the Kelly/max-weight target and clamps only
        # the *shares* to the participation notional, so the weight itself has
        # to be clamped here for the covariance to see the capped book.
        target = sized.target_weight
        capacity: Optional[float] = None
        if adv is not None:
            capacity = participation_rate * adv / equity
            target = min(target, capacity)
        if sized.below_min_notional:
            # `size_position` already refused this position. Keep its refusal
            # instead of re-deriving a weight from the Kelly target, which
            # would resurrect a name the sizing layer just removed.
            raw_weights[symbol] = 0.0
            name_status[symbol] = "below_min_notional"
        else:
            raw_weights[symbol] = target
            if capacity is not None and sized.target_weight > capacity:
                name_status[symbol] = "capacity_capped"
            elif target == 0.0:
                name_status[symbol] = "zero_edge"
            else:
                name_status[symbol] = "ok"

    weights = pd.Series(raw_weights, dtype="float64").reindex(symbols)
    block = covariance.loc[symbols, symbols]

    # The gross clamp comes first, and everything the report publishes is
    # measured on the book *after* it. `sigma_p` is not scale-invariant, so a
    # clamp applied afterwards would publish the volatility of a portfolio the
    # report does not return — the two would differ by exactly the gross factor
    # that was removed from the weights, and `drawdown_proxy` would inherit it.
    gross = float(weights.sum())
    gross_scale = 1.0 / gross if gross > 1.0 else 1.0
    held = weights * gross_scale
    variance = float(held @ block @ held)
    sigma_p = math.sqrt(max(variance, 0.0))

    z_score = statistics.NormalDist().inv_cdf(confidence)
    drawdown = z_score * sigma_p * math.sqrt(horizon_days)
    drawdown_scale = (
        drawdown_budget / drawdown if 0.0 < drawdown_budget < drawdown else 1.0
    )
    # The drawdown ratio is not the only thing that can shrink a book: a
    # per-name cap applied across many names still sums past 100%. The gross
    # cap is the outer clamp, so the drawdown ratio is measured on the already
    # gross-scaled book above and the binding scale is the smaller of the two;
    # `min` keeps the drawdown budget met when both bind, because the smaller
    # factor only shrinks the book further.
    scale = min(drawdown_scale, gross_scale)
    scaled = weights * scale
    total = float(scaled.sum())
    if total > 1.0:  # only reachable through rounding in the product
        scaled = scaled * (1.0 / total)
        total = float(scaled.sum())

    names: list[NameBudget] = []
    kept: list[float] = []
    for symbol in symbols:
        adv = advs[symbol]
        weight = float(scaled[symbol])
        price = prices_at[symbol]
        notional = weight * equity
        if weight > 0.0 and notional < min_notional:
            # Scaling can push a name the caps allowed below the threshold
            # `size_position` uses, so it is refused here for the same reason
            # rather than reported as a position nobody would trade.
            weight = 0.0
            notional = 0.0
            shares = 0
            name_status[symbol] = "below_min_notional"
        else:
            shares = int(notional // price) if price > 0 else 0
        kept.append(weight)
        capacity_weight = None if adv is None else participation_rate * adv / equity
        if name_status[symbol] == "ok" and weight > 0:
            if capacity_weight is not None and weight >= capacity_weight - 1e-12:
                name_status[symbol] = "capacity_capped"
        names.append(
            NameBudget(
                symbol=symbol,
                probability=float(forecasts[symbol]),
                price=price,
                weight=weight,
                notional=notional,
                shares=shares,
                risk_contribution=0.0,  # replaced below, from the kept book
                adv_usd=adv,
                capacity_weight=capacity_weight,
                status=name_status[symbol],
            )
        )

    # A post-scale `min_notional` drop changes the composition of the book.
    # Contributions are only scale-invariant while the names stay put: a name
    # the report no longer holds must not keep a share of the risk, so the
    # shares are recomputed from the final kept weights and renormalised over
    # the names that remain (all zero when nothing is held).
    final = pd.Series(kept, index=symbols, dtype="float64")
    final_variance = float(final @ block @ final)
    if final_variance > 0.0:
        contributions = (final * (block @ final)) / final_variance
        contributions = contributions.fillna(0.0)
    else:  # pragma: no cover - a flat book has no risk to share
        contributions = pd.Series(0.0, index=symbols)
    names = [
        replace(name, risk_contribution=float(contributions[name.symbol]))
        for name in names
    ]

    total_weight = math.fsum(kept)
    if sector_of is None:
        sector_weights: tuple[SectorWeight, ...] = ()
        max_sector = 0.0
    else:
        buckets: dict[str, list[float]] = {}
        for symbol, weight in zip(symbols, kept):
            buckets.setdefault(sector_of[symbol], []).append(weight)
        sector_weights = tuple(
            SectorWeight(sector=sector, weight=math.fsum(values))
            for sector, values in sorted(buckets.items())
        )
        max_sector = max((item.weight for item in sector_weights), default=0.0)
    max_contribution = max((name.risk_contribution for name in names), default=0.0)
    statuses = {name.status for name in names}
    if total_weight == 0.0:
        status = "zero_edge"
    elif gross_scale < 1.0 and gross_scale <= drawdown_scale:
        status = "gross_scaled"
    elif scale < 1.0:
        status = "drawdown_scaled"
    elif flat_names:
        # A name that is flat over the measured window contributes no risk and
        # no correlation: any volatility published for the book is measured on
        # the names that move, and saying so beats reporting `ok`.
        status = "zero_variance"
    elif max_contribution > 0.5 or max_sector > 0.5:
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
        cash_weight=1.0 - total_weight,
        max_contribution=max_contribution,
        status=status,
        names=tuple(names),
        shrinkage_applied=float(applied_shrinkage),
        sector_weights=sector_weights,
    )
    digest = budget_digest(budget_payload(report))
    return BudgetReport(**{**report.__dict__, "budget_hash": digest})
