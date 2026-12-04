"""Correlated scenario paths by block bootstrap (#132).

Whole-row resampling is the cheapest way to keep same-day cross-asset structure
without a copula dependency: one row index feeds every asset, so a path is a
replay of joint history, not a stack of independent draws. The output reuses
:class:`~janus.forecast.quantiles.QuantileForecast`, and its terminal up-share is
shaped so it can be passed straight to
:func:`janus.forecast.scenarios.generate_scenario_tree`.

The rows passed in are taken to be the history. This module holds no timestamps,
so it cannot cut them itself: the caller must filter them to ``as_of`` before
calling. ``as_of`` is required (``ValueError`` if it is naive), recorded in the
notes as provenance, and never re-applied to the rows. The simulation never
invents a return and makes no claim about future performance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Mapping, Sequence

import numpy as np

from .quantiles import QuantileForecast

PROBABILITIES: tuple[float, ...] = (0.1, 0.5, 0.9)


def _parse_as_of(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError(f"as_of must be a datetime or ISO string, got {type(value).__name__}")
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    return stamp


def _correlation(
    terminal: np.ndarray, names: Sequence[str]
) -> dict[str, dict[str, float]]:
    if len(names) == 1:
        return {}
    matrix = np.corrcoef(terminal, rowvar=False)
    return {
        name: {
            other: float(matrix[left, right])
            if np.isfinite(matrix[left, right])
            else 0.0
            for right, other in enumerate(names)
        }
        for left, name in enumerate(names)
    }


@dataclass(frozen=True)
class PathSimulation:
    as_of: datetime
    horizon_days: int
    n_paths: int
    block_size: int
    seed: int
    quantiles_by_asset: dict[str, QuantileForecast]
    correlation: dict[str, dict[str, float]]
    notes: list[str] = field(default_factory=list)
    up_share: float = field(default=0.0, repr=False)

    def direction_probability(self) -> float:
        """Share of paths with a positive terminal return for the first asset.

        "First asset" is the lexicographically first name, so the value does not
        depend on the order the caller inserted the mapping in.
        """

        return float(min(1.0, max(0.0, self.up_share)))


def simulate_paths(
    returns_by_asset: Mapping[str, Sequence[float]],
    *,
    as_of: datetime | str,
    horizon_days: int,
    n_paths: int = 2000,
    block_size: int = 5,
    seed: int = 0,
) -> PathSimulation:
    """Replay joint history in whole-row blocks and summarise terminal paths."""

    if not returns_by_asset:
        raise ValueError("at least one asset is required")
    stamp = _parse_as_of(as_of)
    if horizon_days < 1:
        raise ValueError(f"horizon_days must be >= 1, got {horizon_days}")
    if n_paths < 100:
        raise ValueError(f"n_paths must be >= 100, got {n_paths}")

    # Sorted so that ``up_share`` and every per-asset column depend on the
    # contents of the mapping, not on the caller's insertion order.
    names = sorted(returns_by_asset)
    series: list[np.ndarray] = []
    for name in names:
        values = np.asarray(list(returns_by_asset[name]), dtype=float)
        if values.ndim != 1:
            raise ValueError(f"asset {name!r} must be a one-dimensional sequence")
        bad = np.flatnonzero(~np.isfinite(values))
        if bad.size:
            raise ValueError(f"asset {name!r} has a non-finite value at index {int(bad[0])}")
        series.append(values)
    lengths = {name: values.size for name, values in zip(names, series)}
    if len(set(lengths.values())) != 1:
        ordered = sorted(lengths.items(), key=lambda item: item[1])
        (first, first_len), (second, second_len) = ordered[0], ordered[-1]
        raise ValueError(
            f"assets must have equal lengths: {first!r} has {first_len} rows, "
            f"{second!r} has {second_len}"
        )
    rows = series[0].size
    if block_size < 1 or block_size * 2 > rows:
        raise ValueError(
            f"block_size must be between 1 and half the sample ({rows} rows): "
            f"got {block_size}"
        )

    matrix = np.column_stack(series)
    rng = np.random.default_rng(seed)
    blocks = int(np.ceil(horizon_days / block_size))
    starts = rng.integers(0, rows - block_size + 1, size=(n_paths, blocks))
    offsets = np.arange(block_size)
    index = (starts[:, :, None] + offsets[None, None, :]).reshape(
        n_paths, blocks * block_size
    )[:, :horizon_days]
    sampled = matrix[index]
    terminal = sampled.sum(axis=1)

    quantiles_by_asset = {
        name: QuantileForecast.from_values(
            PROBABILITIES,
            np.quantile(terminal[:, column], PROBABILITIES),
            observations=n_paths,
        )
        for column, name in enumerate(names)
    }
    correlation = _correlation(terminal, names)
    notes = [
        f"block bootstrap of {rows} joint rows, block_size={block_size}, "
        f"horizon_days={horizon_days}, seed={seed}",
        f"history rows supplied for as_of {stamp.isoformat()}; the caller already "
        "cut them, this module cannot re-verify the cut",
        "terminal quantiles are simulated paths, not a forecast of realized returns",
    ]
    return PathSimulation(
        as_of=stamp,
        horizon_days=horizon_days,
        n_paths=n_paths,
        block_size=block_size,
        seed=seed,
        quantiles_by_asset=quantiles_by_asset,
        correlation=correlation,
        notes=notes,
        up_share=float(np.mean(terminal[:, 0] > 0.0)),
    )
