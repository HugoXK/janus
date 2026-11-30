"""Liquidity and capacity features from daily OHLCV bars.

The module is deliberately pure: it takes an as-of frame and returns a report,
so a fixture reproduces the same numbers without a store or a network call. The
service/CLI layer (``JanusService.liquidity_profile`` and ``janus liquidity``)
is responsible for cutting observations and attaching provenance.

Inputs are missing rather than zero when the data is absent. A short history, a
stale frame or a non-positive volume raise typed errors instead of producing a
capacity number from nothing.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pandas as pd

#: Columns a usable bar frame must carry. ``high``/``low`` are required because
#: the range-based spread proxy is meaningless if they are replaced with close.
REQUIRED_COLUMNS = ("close", "high", "low", "volume")

#: Trading days used to annualize a daily volatility estimate.
TRADING_DAYS = 252


class LiquidityError(ValueError):
    """Base class for liquidity input and history failures."""


class LiquidityInputError(LiquidityError):
    """The frame is not a usable OHLCV series."""


class StaleLiquidityInput(LiquidityError):
    """The newest bar is older than the configured staleness window."""


class InsufficientLiquidityHistory(LiquidityError):
    """There are not enough bars at or before ``as_of`` to compute the metrics."""


@dataclass(frozen=True)
class LiquidityConfig:
    """Windows and priors. Every value is part of the result's provenance."""

    adv_window: int = 20
    min_observations: int = 15
    max_staleness_days: int = 5
    impact_coefficient: float = 0.5
    participation_rates: tuple[float, ...] = (0.01, 0.05, 0.10)

    def __post_init__(self) -> None:
        if self.adv_window < 2:
            raise ValueError("adv_window must be at least 2")
        if self.min_observations < 3:
            raise ValueError("min_observations must be at least 3")
        if self.min_observations > self.adv_window:
            raise ValueError("min_observations cannot exceed adv_window")
        if self.max_staleness_days < 0:
            raise ValueError("max_staleness_days cannot be negative")
        if self.impact_coefficient <= 0:
            raise ValueError("impact_coefficient must be positive")
        if not self.participation_rates:
            raise ValueError("participation_rates cannot be empty")
        for rate in self.participation_rates:
            if not 0.0 < rate <= 1.0:
                raise ValueError("each participation rate must be in (0, 1]")


DEFAULT_CONFIG = LiquidityConfig()


@dataclass(frozen=True)
class CapacityBand:
    """One participation assumption and the notional it supports."""

    participation_rate: float
    max_notional_usd: float
    impact_bps: float

    def to_dict(self) -> dict[str, float]:
        return {
            "participation_rate": self.participation_rate,
            "max_notional_usd": self.max_notional_usd,
            "impact_bps": self.impact_bps,
        }


@dataclass(frozen=True)
class LiquidityReport:
    """A reproducible as-of liquidity profile."""

    as_of: datetime
    adv_window: int
    observations: int
    available: int
    first_published_at: datetime
    last_published_at: datetime
    adv_usd: float
    latest_dollar_volume_usd: float
    turnover_ratio: float
    spread_high_low: float
    spread_roll: float
    volatility_daily: float
    volatility_annual: float
    capacity_bands: tuple[CapacityBand, ...]
    impact_coefficient: float
    observation_ids: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    max_staleness_days: int = 5

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "adv_window": self.adv_window,
            "observations": self.observations,
            "available": self.available,
            "max_staleness_days": self.max_staleness_days,
            "first_published_at": self.first_published_at.isoformat(),
            "last_published_at": self.last_published_at.isoformat(),
            "adv_usd": self.adv_usd,
            "latest_dollar_volume_usd": self.latest_dollar_volume_usd,
            "turnover_ratio": self.turnover_ratio,
            "spread_high_low": self.spread_high_low,
            "spread_roll": self.spread_roll,
            "volatility_daily": self.volatility_daily,
            "volatility_annual": self.volatility_annual,
            "impact_coefficient": self.impact_coefficient,
            "capacity_bands": [band.to_dict() for band in self.capacity_bands],
            "observation_ids": list(self.observation_ids),
            "sources": list(self.sources),
        }


def _utc_naive(value: datetime) -> pd.Timestamp:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise LiquidityInputError("as_of must be timezone-aware")
    return pd.Timestamp(value.astimezone(timezone.utc).replace(tzinfo=None))


def _invalid_rows(frame: pd.DataFrame, column: str, predicate) -> list[str]:
    bad: list[str] = []
    for stamp, value in frame[column].items():
        try:
            number = float(value)
        except (TypeError, ValueError):
            bad.append(str(pd.Timestamp(stamp).isoformat()))
            continue
        if not math.isfinite(number) or predicate(number):
            bad.append(str(pd.Timestamp(stamp).isoformat()))
    return bad


def _prepare_frame(prices: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(prices, pd.DataFrame):
        raise LiquidityInputError("prices must be a pandas DataFrame")
    if prices.empty:
        raise LiquidityInputError("prices is empty")
    if not isinstance(prices.index, pd.DatetimeIndex):
        raise LiquidityInputError("prices index must be a DatetimeIndex")

    frame = prices.copy()
    if frame.index.tz is not None:
        frame.index = frame.index.tz_convert("UTC").tz_localize(None)
    frame = frame.sort_index()

    missing = [column for column in REQUIRED_COLUMNS if column not in frame.columns]
    if missing:
        raise LiquidityInputError(
            "prices must include columns: " + ", ".join(missing)
        )
    for column in REQUIRED_COLUMNS:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def _validate_rows(frame: pd.DataFrame) -> None:
    duplicated = frame.index[frame.index.duplicated()].unique()
    if len(duplicated):
        stamps = ", ".join(pd.Timestamp(item).isoformat() for item in duplicated[:5])
        raise LiquidityInputError(
            f"duplicate bar timestamps at or before as_of: {stamps}"
        )

    for column, predicate, label in (
        ("close", lambda value: value <= 0.0, "a positive close"),
        ("high", lambda value: value <= 0.0, "a positive high"),
        ("low", lambda value: value <= 0.0, "a positive low"),
        ("volume", lambda value: value <= 0.0, "a positive volume"),
    ):
        bad = _invalid_rows(frame, column, predicate)
        if bad:
            raise LiquidityInputError(
                f"{column} must be {label} and finite; invalid at {', '.join(bad[:5])}"
            )

    negative_range = frame.index[frame["high"] < frame["low"]]
    if len(negative_range):
        stamps = ", ".join(
            pd.Timestamp(item).isoformat() for item in negative_range[:5]
        )
        raise LiquidityInputError(f"high is below low at {stamps}")


def _provenance(
    series: Optional[pd.Series], index: pd.Index
) -> tuple[str, ...]:
    if series is None:
        return ()
    aligned = series.copy()
    if isinstance(aligned.index, pd.DatetimeIndex) and aligned.index.tz is not None:
        aligned.index = aligned.index.tz_convert("UTC").tz_localize(None)
    return tuple(str(value) for value in aligned.reindex(index).dropna().tolist())


def liquidity_profile(
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    config: LiquidityConfig = DEFAULT_CONFIG,
    provenance: Optional[pd.Series] = None,
    sources: Optional[pd.Series] = None,
) -> LiquidityReport:
    """Compute an as-of liquidity and capacity profile.

    ``prices`` has a ``DatetimeIndex`` and ``close``/``high``/``low``/``volume``
    columns in one consistent adjustment basis. Rows after ``as_of`` are
    dropped before validation, so a future spike cannot change the result.
    """

    stamp = _utc_naive(as_of)
    frame = _prepare_frame(prices)
    frame = frame.loc[frame.index <= stamp]
    if frame.empty:
        raise InsufficientLiquidityHistory(
            f"no bars published at or before {as_of.isoformat()}"
        )
    _validate_rows(frame)

    last_stamp = frame.index[-1]
    age = stamp - last_stamp
    if age > timedelta(days=config.max_staleness_days):
        raise StaleLiquidityInput(
            f"newest bar {pd.Timestamp(last_stamp).isoformat()} is "
            f"{age.days} days older than as_of; limit is "
            f"{config.max_staleness_days} days"
        )

    if len(frame) < config.min_observations:
        raise InsufficientLiquidityHistory(
            f"{len(frame)} bars at or before as_of; need "
            f"{config.min_observations} for a {config.adv_window}-day window"
        )

    window = frame.iloc[-config.adv_window :]
    dollar_volume = window["close"].astype(float) * window["volume"].astype(float)
    adv = float(dollar_volume.mean())
    latest_dollar_volume = float(dollar_volume.iloc[-1])

    average_volume = float(window["volume"].astype(float).mean())
    turnover_ratio = float(window["volume"].astype(float).iloc[-1]) / average_volume

    mid = (window["high"].astype(float) + window["low"].astype(float)) / 2.0
    spread_series = (window["high"].astype(float) - window["low"].astype(float)) / mid
    spread_high_low = float(spread_series.mean())

    returns = window["close"].astype(float).pct_change().dropna()
    volatility_daily = float(returns.std(ddof=1))
    if not math.isfinite(volatility_daily):
        volatility_daily = 0.0

    roll_spread = 0.0
    if len(returns) >= 2:
        covariance = float(returns.iloc[1:].cov(returns.iloc[:-1]))
        if math.isfinite(covariance):
            roll_spread = 2.0 * math.sqrt(max(0.0, -covariance))

    bands = []
    for rate in sorted(config.participation_rates):
        bands.append(
            CapacityBand(
                participation_rate=rate,
                max_notional_usd=adv * rate,
                impact_bps=config.impact_coefficient
                * volatility_daily
                * math.sqrt(rate)
                * 10_000.0,
            )
        )

    first_stamp = window.index[0]
    return LiquidityReport(
        as_of=as_of.astimezone(timezone.utc),
        adv_window=config.adv_window,
        observations=len(window),
        available=len(frame),
        first_published_at=first_stamp.to_pydatetime().replace(tzinfo=timezone.utc),
        last_published_at=last_stamp.to_pydatetime().replace(tzinfo=timezone.utc),
        adv_usd=adv,
        latest_dollar_volume_usd=latest_dollar_volume,
        turnover_ratio=turnover_ratio,
        spread_high_low=spread_high_low,
        spread_roll=roll_spread,
        volatility_daily=volatility_daily,
        volatility_annual=volatility_daily * math.sqrt(TRADING_DAYS),
        capacity_bands=tuple(bands),
        impact_coefficient=config.impact_coefficient,
        observation_ids=_provenance(provenance, window.index),
        sources=tuple(
            sorted(
                {str(value) for value in _provenance(sources, window.index) if value}
            )
        ),
        max_staleness_days=config.max_staleness_days,
    )
