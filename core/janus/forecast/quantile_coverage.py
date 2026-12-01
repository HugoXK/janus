from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

from ..memory.store import JanusStore

# The Wilson 95% score interval, pinned so a run cannot drift with a library.
WILSON_Z = 1.959963984540054
# Same acceptance band as tests/test_quantiles.py for a nominal 0.80 interval.
COVERAGE_TOLERANCE = 0.05
DEFAULT_MIN_N = 20


def validate_quantiles(
    quantiles: Optional[Mapping[str, float]],
) -> dict[str, float]:
    """Validate a ``level -> return`` map for a stored quantile forecast.

    The coverage report can only judge an interval, so the write path has to
    refuse a map that is not one: every level parses as a number in ``(0, 1)``,
    there are at least two levels, the values do not decrease as the level
    rises, and the widest pair has a positive width. Only ``None`` means "no
    quantiles"; an empty map is a caller mistake, not an implicit opt-out.
    """

    if quantiles is None:
        return {}
    if not isinstance(quantiles, Mapping):
        raise ValueError("quantiles must be an object of level -> value")

    pairs: list[tuple[float, float]] = []
    for key, value in quantiles.items():
        # A padded key would carry its whitespace into a label; refuse it here
        # rather than let it split a report line later.
        if isinstance(key, str) and key != key.strip():
            raise ValueError(
                f"quantiles level {key!r} must not carry surrounding whitespace"
            )
        try:
            level = float(key)
        except (TypeError, ValueError):
            raise ValueError(f"quantiles level {key!r} is not a number") from None
        if not math.isfinite(level) or not 0.0 < level < 1.0:
            raise ValueError(f"quantiles level {key!r} must be in (0, 1)")
        # float(True) is 1.0, so a boolean would otherwise store a 100% return.
        if isinstance(value, bool):
            raise ValueError(
                f"quantiles value at level {key!r} must be a number, not a boolean"
            )
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(
                f"quantiles value at level {key!r} is not a number"
            ) from None
        if not math.isfinite(number):
            raise ValueError(f"quantiles value at level {key!r} must be finite")
        pairs.append((level, number))

    if len(pairs) < 2:
        raise ValueError("quantiles needs at least two levels")
    pairs.sort(key=lambda pair: pair[0])
    for (before_level, before), (after_level, after) in zip(pairs, pairs[1:]):
        if after_level == before_level:
            raise ValueError("quantiles has duplicate levels")
        if after < before:
            raise ValueError("quantiles values must not decrease with the level")
    if pairs[-1][1] <= pairs[0][1]:
        raise ValueError("quantiles widest pair must have hi > lo")
    return {str(key): float(value) for key, value in quantiles.items()}


def wilson_interval(hits: int, n: int) -> tuple[float, float]:
    """Wilson score interval for ``hits`` out of ``n`` at the pinned z."""

    if n <= 0:
        raise ValueError("n must be positive")
    proportion = hits / n
    denominator = 1.0 + WILSON_Z * WILSON_Z / n
    centre = (proportion + WILSON_Z * WILSON_Z / (2 * n)) / denominator
    spread = (
        WILSON_Z
        * math.sqrt(
            proportion * (1.0 - proportion) / n
            + WILSON_Z * WILSON_Z / (4 * n * n)
        )
        / denominator
    )
    return (max(0.0, centre - spread), min(1.0, centre + spread))


@dataclass
class _Tally:
    nominal: float
    n: int = 0
    hits: int = 0


class _Unscored(Exception):
    """A settled row that cannot be scored, carrying its skip reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _levels(quantiles: Mapping[str, float]) -> list[tuple[float, float]]:
    pairs: list[tuple[float, float]] = []
    for key, value in quantiles.items():
        if isinstance(value, bool):
            raise _Unscored("boolean_quantile_value")
        try:
            level = float(key)
            number = float(value)
        except (TypeError, ValueError):
            raise _Unscored("unparseable_quantile_key") from None
        if not math.isfinite(level) or not 0.0 < level < 1.0:
            raise _Unscored("invalid_quantile_level")
        if not math.isfinite(number):
            raise _Unscored("non_finite_quantile_value")
        pairs.append((level, number))
    if len(pairs) < 2:
        raise _Unscored("insufficient_quantile_levels")
    pairs.sort(key=lambda pair: pair[0])
    for (before_level, before), (after_level, after) in zip(pairs, pairs[1:]):
        # Rows written before the validator landed were never checked: two keys
        # for one level would be scored as a zero-width interval, and a
        # decreasing value would be scored on a narrower envelope than stored.
        if after_level == before_level:
            raise _Unscored("duplicate_quantile_level")
        if after < before:
            raise _Unscored("non_monotone_quantile_value")
    if pairs[-1][1] <= pairs[0][1]:
        raise _Unscored("degenerate_interval")
    return pairs


def _prices(realized: Mapping[str, Any]) -> tuple[float, float]:
    start = realized.get("start_price")
    end = realized.get("end_price")
    if start is None and end is None:
        raise _Unscored("missing_price_pair")
    if start is None:
        raise _Unscored("missing_start_price")
    if end is None:
        raise _Unscored("missing_end_price")
    try:
        start_value = float(start)
        end_value = float(end)
    except (TypeError, ValueError):
        raise _Unscored("unparseable_price") from None
    if not math.isfinite(start_value) or not math.isfinite(end_value):
        raise _Unscored("non_finite_price")
    if start_value <= 0.0:
        raise _Unscored("non_positive_start_price")
    return start_value, end_value


def _stat(tally: _Tally, min_n: int) -> dict[str, Any]:
    n = tally.n
    hits = tally.hits
    proportion = hits / n if n else None
    coverage: Optional[float] = round(proportion, 6) if proportion is not None else None
    wilson_lo: Optional[float] = None
    wilson_hi: Optional[float] = None
    if n:
        low, high = wilson_interval(hits, n)
        wilson_lo = round(low, 6)
        wilson_hi = round(high, 6)
    if n < min_n:
        verdict = "insufficient"
    elif (
        proportion is not None
        and abs(proportion - tally.nominal) <= COVERAGE_TOLERANCE
    ):
        verdict = "ok"
    else:
        verdict = "off"
    return {
        "n": n,
        "hits": hits,
        "coverage": coverage,
        "nominal": round(tally.nominal, 6),
        "wilson_lo": wilson_lo,
        "wilson_hi": wilson_hi,
        "verdict": verdict,
    }


def quantile_coverage_report(
    store: JanusStore,
    *,
    horizon: Optional[str] = None,
    min_n: int = DEFAULT_MIN_N,
    as_of: Optional[datetime] = None,
) -> dict[str, Any]:
    """Score stored quantile intervals against settled price returns.

    The only input is the ledger: a prediction whose ``quantiles`` are not
    empty, paired with an outcome that carries both ``start_price`` and
    ``end_price``. A row that cannot be scored is listed in ``skipped`` with a
    reason instead of being dropped silently, and the counts never guess.

    ``as_of`` cuts the cohort: only predictions stamped at or before it are
    examined, and each is scored by its eventual settlement — retrospective
    scoring, but never seeing a forecast that did not exist at the cut.
    """

    if min_n < 1:
        raise ValueError("min_n must be at least 1")
    if as_of is not None and as_of.tzinfo is None:
        raise ValueError("as_of must carry a timezone offset")

    by_level: dict[str, _Tally] = {}
    by_horizon: dict[str, dict[str, _Tally]] = {}
    skipped: list[dict[str, str]] = []
    rows_examined = 0
    rows_used = 0

    for prediction, outcome in store.settled_predictions():
        if not prediction.quantiles:
            # Not a quantile forecast; it has nothing to add to this report.
            continue
        if horizon is not None and prediction.horizon != horizon:
            continue
        if as_of is not None and prediction.as_of > as_of:
            continue
        rows_examined += 1

        try:
            levels = _levels(prediction.quantiles)
            realized = outcome.realized_value
            if not isinstance(realized, Mapping):
                raise _Unscored("unparseable_realized_value")
            start, end = _prices(realized)
        except _Unscored as problem:
            skipped.append({"prediction_id": prediction.id, "reason": problem.reason})
            continue

        lo_level, lo = levels[0]
        hi_level, hi = levels[-1]
        # Canonical from the parsed levels, never from the stored key strings:
        # "0.1", "0.10" and a full-width "٠.١" are one level, not three tallies.
        label = f"{lo_level:.6f}-{hi_level:.6f}"
        nominal = hi_level - lo_level
        value = (end - start) / start
        hit = lo <= value <= hi
        tally = by_level.setdefault(label, _Tally(nominal=nominal))
        tally.n += 1
        if hit:
            tally.hits += 1
        # A horizon slice is its own tally: sharing the pooled object would
        # report the whole ledger under every horizon.
        slice_tally = by_horizon.setdefault(prediction.horizon, {}).setdefault(
            label, _Tally(nominal=nominal)
        )
        slice_tally.n += 1
        if hit:
            slice_tally.hits += 1
        rows_used += 1

    return {
        "as_of": as_of.isoformat() if as_of is not None else None,
        "by_level": {
            label: _stat(tally, min_n) for label, tally in sorted(by_level.items())
        },
        "by_horizon": {
            horizon_key: {
                label: _stat(tally, min_n)
                for label, tally in sorted(levels.items())
            }
            for horizon_key, levels in sorted(by_horizon.items())
        },
        "min_n": min_n,
        "tolerance": COVERAGE_TOLERANCE,
        "wilson_z": WILSON_Z,
        "rows_examined": rows_examined,
        "rows_used": rows_used,
        "skipped": sorted(skipped, key=lambda entry: entry["prediction_id"]),
    }


def level_span(quantiles: Mapping[str, float]) -> str:
    """Render the outermost stored levels, tolerating a legacy key format."""

    pairs: list[tuple[float, float]] = []
    for key, value in quantiles.items():
        try:
            pairs.append((float(key), float(value)))
        except (TypeError, ValueError):
            continue
    if not pairs:
        return "q=[]"
    pairs.sort(key=lambda pair: pair[0])
    return f"q=[{pairs[0][1]:.6f},{pairs[-1][1]:.6f}]"
