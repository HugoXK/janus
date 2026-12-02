from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

WINSOR_LOW_PERCENT = 5.0
WINSOR_HIGH_PERCENT = 95.0
MIN_WINSOR_NAMES = 5


class FactorInputError(ValueError):
    """Invalid input the caller must fix (CLI exit 2)."""


class FactorDataError(ValueError):
    """Insufficient or degenerate data (CLI exit 3)."""


@dataclass(frozen=True)
class FactorDefinition:
    name: str
    version: str
    inputs: tuple[str, ...]
    window: int
    sign: int
    description: str


FACTORS_V1: tuple[FactorDefinition, ...] = (
    FactorDefinition(
        name="momentum_63",
        version="v1",
        inputs=("close",),
        window=63,
        sign=1,
        description="63-session simple return",
    ),
    FactorDefinition(
        name="low_vol_63",
        version="v1",
        inputs=("close",),
        window=63,
        sign=-1,
        description="Negated annualized 63-session realized volatility",
    ),
    FactorDefinition(
        name="liquidity_21",
        version="v1",
        inputs=("close", "volume"),
        window=21,
        sign=1,
        description="Mean dollar volume over 21 sessions, in millions",
    ),
)


@dataclass(frozen=True)
class FactorValue:
    raw: float
    winsorized: float
    z: float


@dataclass(frozen=True)
class FactorPanel:
    as_of: datetime
    rows: Mapping[str, Mapping[str, FactorValue]]
    session_counts: Mapping[str, int]
    factor_versions: Mapping[str, str]
    winsorized: bool

    def to_dict(self) -> dict[str, Any]:
        ordered = sorted(self.rows)
        return {
            "as_of": self.as_of.isoformat(),
            "winsorized": self.winsorized,
            "factor_versions": dict(sorted(self.factor_versions.items())),
            "sessions": {symbol: self.session_counts[symbol] for symbol in ordered},
            "rows": [
                {
                    "symbol": symbol,
                    "factors": {
                        name: {
                            "raw": value.raw,
                            "winsorized": value.winsorized,
                            "z": value.z,
                        }
                        for name, value in sorted(self.rows[symbol].items())
                    },
                }
                for symbol in ordered
            ],
            "factors_hash": factors_hash(self),
        }


PANEL_COLUMNS = ("date", "symbol", "close", "volume")


def load_panel_csv(
    path: Any, *, require_volume: bool = True
) -> tuple[pd.DataFrame, Optional[pd.DataFrame]]:
    """Load a long ``date,symbol,close[,volume]`` CSV into wide panels.

    ``require_volume=False`` accepts a close-only panel and returns ``None`` for
    the volume frame; the default keeps the factor contract unchanged.
    """

    columns = PANEL_COLUMNS if require_volume else ("date", "symbol", "close")
    try:
        frame = pd.read_csv(path)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise FactorInputError(f"invalid input — cannot read {path}: {exc}") from exc
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise FactorInputError("invalid input — missing column(s): " + ", ".join(missing))
    try:
        frame["date"] = pd.to_datetime(frame["date"], utc=True)
        frame["close"] = frame["close"].astype(float)
        if require_volume:
            frame["volume"] = frame["volume"].astype(float)
    except (TypeError, ValueError) as exc:
        raise FactorInputError(f"invalid input — {exc}") from exc
    checked = ["close", "volume"] if require_volume else ["close"]
    if frame[checked].isna().any().any():
        raise FactorInputError("invalid input — missing close or volume")
    if frame.duplicated(["date", "symbol"]).any():
        raise FactorInputError("invalid input — duplicate (date, symbol) row")
    prices = frame.pivot(index="date", columns="symbol", values="close").sort_index()
    volumes = (
        frame.pivot(index="date", columns="symbol", values="volume").sort_index()
        if require_volume
        else None
    )
    if prices.isna().any().any():
        raise FactorInputError(
            "invalid input — panel is missing a close for at least one (date, symbol)"
        )
    return prices, volumes


def factors_hash(panel: FactorPanel) -> str:
    """Hash the sorted ``(symbol, factor, z)`` triples."""

    payload = [
        [symbol, [[name, panel.rows[symbol][name].z] for name in sorted(panel.rows[symbol])]]
        for symbol in sorted(panel.rows)
    ]
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _naive_index(index: pd.Index) -> pd.DatetimeIndex:
    try:
        stamps = pd.DatetimeIndex(index)
    except (TypeError, ValueError) as exc:
        raise FactorInputError("invalid input — panel index must be session dates") from exc
    if stamps.tz is not None:
        stamps = stamps.tz_convert("UTC").tz_localize(None)
    return stamps


def _momentum(close: pd.Series, window: int) -> float:
    return float(close.iloc[-1] / close.iloc[-1 - window] - 1.0)


def _low_vol(close: pd.Series, window: int) -> float:
    returns = close.pct_change().dropna()
    if len(returns) < window:
        raise FactorDataError("insufficient returns")
    return float(returns.iloc[-window:].std(ddof=1)) * math.sqrt(252.0)


def _liquidity(close: pd.Series, volume: pd.Series, window: int) -> float:
    dollar = (close.iloc[-window:] * volume.iloc[-window:]).mean()
    return float(dollar) / 1_000_000.0


def _raw_value(
    factor: FactorDefinition,
    close: pd.Series,
    volume: pd.Series,
) -> float:
    if factor.name == "momentum_63":
        return factor.sign * _momentum(close, factor.window)
    if factor.name == "low_vol_63":
        return factor.sign * _low_vol(close, factor.window)
    if factor.name == "liquidity_21":
        return factor.sign * _liquidity(close, volume, factor.window)
    raise FactorInputError(f"invalid input — unknown factor {factor.name}")


def factor_exposures(
    prices: pd.DataFrame,
    volumes: pd.DataFrame,
    *,
    as_of: datetime,
    factors: Sequence[FactorDefinition] = FACTORS_V1,
    winsorize: bool = True,
) -> FactorPanel:
    """Compute deterministic cross-sectional factor exposures.

    ``prices`` and ``volumes`` are wide panels indexed by session date with one
    column per symbol. Only rows at or before ``as_of`` are used; the whole
    cross-section fails if any symbol lacks the required history.

    A factor's ``sign`` is its orientation: raw values are multiplied by it, so
    a positive z-score always means "more of the exposure", and ``low_vol_63``
    reports negated volatility rather than volatility. Row order is
    deterministic (``symbol`` ascending); the CLI applies its own display order.
    """

    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise FactorInputError("as_of must be timezone-aware")
    if not factors:
        raise FactorInputError("invalid input — no factors requested")

    stamp = pd.Timestamp(as_of).tz_convert("UTC").tz_localize(None)
    frame_prices = prices.copy()
    frame_prices.index = _naive_index(frame_prices.index)
    frame_prices = frame_prices.sort_index()
    frame_prices = frame_prices.loc[frame_prices.index <= stamp]

    frame_volumes = volumes.copy()
    frame_volumes.index = _naive_index(frame_volumes.index)
    frame_volumes = frame_volumes.sort_index()
    frame_volumes = frame_volumes.loc[frame_volumes.index <= stamp]

    symbols = sorted(str(column) for column in frame_prices.columns)
    if not symbols:
        raise FactorDataError("insufficient data — no prices at or before as_of")

    volume_windows = [factor.window for factor in factors if "volume" in factor.inputs]
    if volume_windows:
        missing_volumes = [symbol for symbol in symbols if symbol not in frame_volumes.columns]
        if missing_volumes:
            raise FactorInputError(
                "invalid input — missing volume for " + ", ".join(missing_volumes)
            )

    needed = max(factor.window for factor in factors) + 1
    session_counts: dict[str, int] = {}
    for symbol in symbols:
        close = frame_prices[symbol].dropna()
        session_counts[symbol] = len(close)
        if len(close) < needed:
            raise FactorDataError(
                f"insufficient data — {symbol} has {len(close)} sessions, needs {needed}"
            )
        bad = close[close <= 0]
        if not bad.empty:
            when = bad.index[0]
            raise FactorInputError(
                f"invalid input — {symbol} close {float(bad.iloc[0])} on {when.date()}"
            )
        if not volume_windows:
            continue
        volume = frame_volumes[symbol].reindex(close.index)
        if volume.isna().any():
            raise FactorInputError(f"invalid input — {symbol} has missing volume")
        window = max(volume_windows)
        if float(volume.iloc[-window:].abs().sum()) == 0.0:
            raise FactorInputError(
                f"invalid input — {symbol} volume is zero for every session "
                f"in the last {window} sessions"
            )

    raw: dict[str, dict[str, float]] = {symbol: {} for symbol in symbols}
    for symbol in symbols:
        close = frame_prices[symbol].dropna().astype(float)
        volume = frame_volumes[symbol].reindex(close.index).astype(float)
        for factor in factors:
            raw[symbol][factor.name] = _raw_value(factor, close, volume)

    clipped: dict[str, dict[str, float]] = {symbol: {} for symbol in symbols}
    factor_stats: dict[str, tuple[float, float]] = {}
    any_winsorized = False
    for factor in factors:
        series = np.array([raw[symbol][factor.name] for symbol in symbols], dtype=float)
        if not np.isfinite(series).all():
            raise FactorInputError(f"invalid input — {factor.name} produced a non-finite value")
        if winsorize and len(symbols) >= MIN_WINSOR_NAMES:
            low, high = np.percentile(series, [WINSOR_LOW_PERCENT, WINSOR_HIGH_PERCENT])
            bounded = np.clip(series, low, high)
            any_winsorized = True
        else:
            bounded = series
        spread = float(np.std(bounded, ddof=0))
        if not math.isfinite(spread) or spread <= 0.0:
            raise FactorDataError(
                f"degenerate cross-section — {factor.name} has zero variance "
                f"across {len(symbols)} names"
            )
        factor_stats[factor.name] = (float(np.mean(bounded)), spread)
        for index, symbol in enumerate(symbols):
            clipped[symbol][factor.name] = float(bounded[index])

    rows: dict[str, dict[str, FactorValue]] = {}
    for symbol in symbols:
        rows[symbol] = {}
        for factor in factors:
            mean, spread = factor_stats[factor.name]
            bounded_value = clipped[symbol][factor.name]
            rows[symbol][factor.name] = FactorValue(
                raw=raw[symbol][factor.name],
                winsorized=bounded_value,
                z=(bounded_value - mean) / spread,
            )

    return FactorPanel(
        as_of=as_of,
        rows=rows,
        session_counts=session_counts,
        factor_versions={factor.name: factor.version for factor in factors},
        winsorized=any_winsorized,
    )
