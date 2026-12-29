from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

# The nullable fundamentals columns added by contract-version 2. They are
# documented in docs/ANALYSIS.md; there is deliberately no runtime VERSION
# constant and no version key on the returned frame.
FUNDAMENTAL_FIELDS = ("pe_ratio", "revenue_growth_yoy")


class SectorFundamentalsError(ValueError):
    """A fundamentals row cannot be used in the sector contract.

    The message and the ``sector`` / ``field`` attributes name the offending
    row so a caller can point at it without parsing a frame dump.
    """

    def __init__(self, sector: str, field: str, reason: str) -> None:
        self.sector = sector
        self.field = field
        super().__init__(f"sector {sector!r} field {field!r}: {reason}")


class SectorSmoothingError(ValueError):
    """Unsupported RRG smoothing mode."""

    def __init__(self, smoothing: str) -> None:
        self.smoothing = smoothing
        super().__init__(
            f"unsupported smoothing {smoothing!r}; accepted values: none, jdk"
        )


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def _select_fundamentals(
    fundamentals: pd.DataFrame | None,
    sectors: pd.Index,
    as_of: datetime | None,
) -> tuple[dict[str, pd.Series], set[str], set[str], int]:
    """Pick the latest visible vintage per sector.

    Returns the selected row per sector, the sectors that have at least one
    linked row, the sectors with a row visible at ``as_of``, and the number of
    rows dropped for having no usable sector link or no placeable
    ``published_at``.
    """

    if fundamentals is None or fundamentals.empty:
        return {}, set(), set(), 0

    if "sector" in fundamentals.columns:
        sector_values = fundamentals["sector"].tolist()
    else:
        sector_values = list(fundamentals.index)

    canonical = {str(sector) for sector in sectors}

    dated = "published_at" in fundamentals.columns
    if dated:
        if as_of is None:
            raise ValueError("as_of is required when fundamentals carry published_at")
        if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
            raise ValueError(
                "as_of must be timezone-aware when fundamentals carry published_at"
            )
        as_of_utc = pd.Timestamp(as_of).tz_convert("UTC")
        published = pd.to_datetime(fundamentals["published_at"], utc=True, errors="coerce")
    else:
        as_of_utc = None
        published = None

    linked: set[str] = set()
    visible: set[str] = set()
    positions: dict[str, int] = {}
    skipped = 0
    for position, raw_sector in enumerate(sector_values):
        if pd.isna(raw_sector):
            skipped += 1
            continue
        sector = str(raw_sector)
        if sector not in canonical:
            skipped += 1
            continue
        linked.add(sector)
        if published is not None:
            stamp = published.iloc[position]
            if pd.isna(stamp):
                skipped += 1
                continue
            if stamp > as_of_utc:
                continue
        visible.add(sector)
        current = positions.get(sector)
        if current is None:
            positions[sector] = position
        elif published is None:
            # Without vintages the caller's row order is the only ordering.
            positions[sector] = position
        elif published.iloc[position] >= published.iloc[current]:
            # Latest vintage wins; a tie keeps the later input row.
            positions[sector] = position

    selected = {
        sector: fundamentals.iloc[position] for sector, position in positions.items()
    }
    return selected, linked, visible, skipped


def _fundamental_values(sector: str, row: pd.Series) -> dict[str, float | None]:
    price = _number(row.get("price"))
    shares = _number(row.get("shares_outstanding"))
    if price is not None and price < 0:
        raise SectorFundamentalsError(
            sector, "price", f"must be non-negative, got {price}"
        )
    if shares is not None and shares <= 0:
        raise SectorFundamentalsError(
            sector, "shares_outstanding", f"must be positive, got {shares}"
        )

    pe_ratio = _number(row.get("pe_ratio"))
    if pe_ratio is None and price is not None:
        eps = _number(row.get("eps"))
        if eps is not None and eps > 0:
            pe_ratio = price / eps
    return {
        "pe_ratio": pe_ratio,
        "revenue_growth_yoy": _number(row.get("revenue_growth_yoy")),
    }


def _attach_fundamentals(
    frame: pd.DataFrame,
    fundamentals: pd.DataFrame | None,
    as_of: datetime | None,
) -> pd.DataFrame:
    selected, linked, visible, skipped = _select_fundamentals(
        fundamentals, frame.index, as_of
    )
    pe_values: list[float | None] = []
    growth_values: list[float | None] = []
    coverage: list[str] = []
    for sector in frame.index:
        name = str(sector)
        row = selected.get(name)
        if row is None:
            pe_values.append(None)
            growth_values.append(None)
            coverage.append(
                "not-yet-published"
                if name in linked and name not in visible
                else "missing"
            )
            continue
        values = _fundamental_values(name, row)
        pe_values.append(values["pe_ratio"])
        growth_values.append(values["revenue_growth_yoy"])
        present = sum(value is not None for value in values.values())
        coverage.append(
            "ok" if present == len(FUNDAMENTAL_FIELDS) else "partial" if present else "missing"
        )

    # Object dtype keeps the literal None that the contract promises. A dict
    # passed to fillna only touches the named v1 columns, and these columns are
    # attached afterwards, so a missing fundamental can never become 0.0.
    frame["pe_ratio"] = pd.Series(pe_values, index=frame.index, dtype=object)
    frame["revenue_growth_yoy"] = pd.Series(growth_values, index=frame.index, dtype=object)
    frame["coverage"] = pd.Series(coverage, index=frame.index, dtype=object)
    frame.attrs["skipped_fundamentals"] = skipped
    return frame


def relative_returns(
    sector_prices: pd.DataFrame,
    benchmark: pd.Series,
    window: int = 63,
) -> pd.DataFrame:
    """Relative return per sector over ``window`` days.

    Returns a time-indexed DataFrame with one column per sector.
    """

    sectors = sector_prices
    bench = benchmark.reindex(sectors.index).ffill()
    sector_return = sectors / sectors.shift(window) - 1.0
    bench_return = bench / bench.shift(window) - 1.0
    return sector_return.sub(bench_return, axis=0)


def classify_quadrant(rs_ratio: float, rs_momentum: float) -> str:
    if not (np.isfinite(rs_ratio) and np.isfinite(rs_momentum)):
        return "neutral"
    if rs_ratio >= 100.0 and rs_momentum >= 100.0:
        return "leading"
    if rs_ratio < 100.0 and rs_momentum >= 100.0:
        return "weakening"
    if rs_ratio < 100.0 and rs_momentum < 100.0:
        return "lagging"
    return "improving"


def _trailing_wma(series: pd.DataFrame) -> pd.DataFrame:
    """Trailing 5-period weighted moving average with weights 1..5."""

    weights = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    values = series.to_numpy(dtype=float)
    smoothed = np.full(values.shape, np.nan, dtype=float)
    for end in range(4, len(values)):
        window = values[end - 4 : end + 1]
        valid = np.isfinite(window).all(axis=0)
        if valid.any():
            smoothed[end, valid] = (window[:, valid].T @ weights) / weights.sum()
    return pd.DataFrame(smoothed, index=series.index, columns=series.columns)


def rrg_coordinates(
    sector_prices: pd.DataFrame,
    benchmark: pd.Series,
    window: int = 63,
    momentum_window: int = 21,
    smoothing: str = "none",
) -> pd.DataFrame:
    """Relative Rotation Graph coordinates.

    ``rs_ratio`` and ``rs_momentum`` are normalized around 100. The default
    ``smoothing="none"`` returns the unsmoothed latest coordinates.
    ``smoothing="jdk"`` replaces each series with a trailing 5-period weighted
    moving average (weights 1..5 oldest to newest, ``min_periods=5``, no
    look-ahead or back-fill) before quadrant classification. Other smoothing
    values raise :class:`SectorSmoothingError`.
    """

    if smoothing not in ("none", "jdk"):
        raise SectorSmoothingError(smoothing)

    sectors = sector_prices
    bench = benchmark.reindex(sectors.index).ffill()
    rs = sectors.div(bench, axis=0)
    rolling_mean = rs.rolling(window=window, min_periods=window).mean()
    rs_ratio = 100.0 * rs.div(rolling_mean)
    rs_momentum = 100.0 * rs_ratio.div(rs_ratio.shift(momentum_window))
    if smoothing == "jdk":
        rs_ratio = _trailing_wma(rs_ratio)
        rs_momentum = _trailing_wma(rs_momentum)

    latest_ratio = rs_ratio.iloc[-1] if len(rs_ratio) else pd.Series(dtype=float)
    latest_momentum = rs_momentum.iloc[-1] if len(rs_momentum) else pd.Series(dtype=float)
    rows = []
    for sector in sectors.columns:
        ratio = float(latest_ratio.get(sector, float("nan")))
        momentum = float(latest_momentum.get(sector, float("nan")))
        rows.append(
            {
                "sector": sector,
                "rs_ratio": ratio,
                "rs_momentum": momentum,
                "quadrant": classify_quadrant(ratio, momentum),
            }
        )
    return pd.DataFrame(rows).set_index("sector")


def sector_breadth(prices: pd.DataFrame, window: int = 50) -> pd.Series:
    ma = prices.rolling(window=window, min_periods=window).mean()
    latest = (prices > ma).iloc[-1] if len(prices) else pd.Series(dtype=float)
    return latest.astype(float)


def sector_snapshot(
    sector_prices: pd.DataFrame,
    benchmark: pd.Series,
    window: int = 63,
    breadth_window: int = 50,
    *,
    fundamentals: pd.DataFrame | None = None,
    as_of: datetime | None = None,
    smoothing: str = "none",
) -> pd.DataFrame:
    """Price rotation plus the nullable sector fundamentals (contract v2).

    ``fundamentals`` is a long frame, one row per sector vintage, with a
    ``sector`` column (or a sector index) and any of ``pe_ratio``,
    ``revenue_growth_yoy``, ``published_at``, ``price``, ``eps`` and
    ``shares_outstanding``. When ``published_at`` is present, only rows at or
    before ``as_of`` participate and the latest visible vintage wins; ``as_of``
    is then required and must be timezone-aware. Without ``published_at`` the
    caller is asserting that the rows are already an as-of view.

    A sector with no usable fundamentals keeps ``None`` in both fields and gets
    a ``coverage`` note (``ok``, ``partial``, ``not-yet-published`` or
    ``missing``); it is never filled with ``0.0``. Rows whose sector is missing
    or unknown are skipped and counted in ``frame.attrs["skipped_fundamentals"]``.
    A negative ``price`` or a non-positive ``shares_outstanding`` raises
    :class:`SectorFundamentalsError` naming the sector and field.

    ``smoothing`` is forwarded to :func:`rrg_coordinates`; the existing
    ``fillna(100.0)`` for both RRG axes is unchanged.
    """

    rrg = rrg_coordinates(sector_prices, benchmark, window=window, smoothing=smoothing)
    returns = relative_returns(sector_prices, benchmark, window=63)
    latest_returns = returns.iloc[-1].rename("relative_return_63d") if len(returns) else None
    breadth = sector_breadth(sector_prices, breadth_window)
    frame = rrg.join(breadth.rename("breadth"))
    if latest_returns is not None:
        frame = frame.join(latest_returns)
    else:
        frame["relative_return_63d"] = 0.0
    frame = frame.fillna(
        {
            "rs_ratio": 100.0,
            "rs_momentum": 100.0,
            "relative_return_63d": 0.0,
            "breadth": 0.0,
        }
    )
    return _attach_fundamentals(frame, fundamentals, as_of)
