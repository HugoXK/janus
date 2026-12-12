"""Dashboard-shaped calibration drift (#42).

`forecast/drift.py` answers the monitoring question with per-slice statistics and
citations. This module reshapes that answer for a dashboard panel: one entry per
horizon and per regime, each carrying `status`, `recent_brier`,
`reference_brier`, `samples` and the counts behind them, with
``insufficient_sample`` as an explicit status instead of an exception.

The statistic itself is not redefined here; the recent/baseline comparison comes
from :func:`janus.forecast.drift.build_drift_report`. The only addition is the
count-only pre-check, so that a cohort below the floor is a reportable state
rather than the ``InsufficientHistory`` raise the research path uses.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Mapping, Optional

from ..analysis.regime_source import pin_regime_provenance
from .drift import (
    DEFAULT_BASELINE_DAYS,
    DEFAULT_MIN_SAMPLES,
    DEFAULT_THRESHOLDS,
    DEFAULT_WINDOW_DAYS,
    METRICS,
    DriftError,
    DriftSlice,
    SettledPoint,
    _aware,
    build_drift_report,
)

DRIFT_DASHBOARD_VERSION = "calibration-drift-dashboard-v1"


@dataclass(frozen=True)
class _Counts:
    recent: int
    baseline: int
    recent_from: datetime
    baseline_from: datetime


def _counts(
    points: Iterable[SettledPoint],
    *,
    as_of: datetime,
    window_days: int,
    baseline_days: int,
) -> _Counts:
    recent_from = as_of - timedelta(days=window_days)
    baseline_from = recent_from - timedelta(days=baseline_days)
    recent = 0
    baseline = 0
    for point in points:
        if point.realized_at > as_of:
            continue
        if point.realized_at <= baseline_from:
            continue
        if point.realized_at > recent_from:
            recent += 1
        else:
            baseline += 1
    return _Counts(
        recent=recent,
        baseline=baseline,
        recent_from=recent_from,
        baseline_from=baseline_from,
    )


def _panel(slice_: DriftSlice, thresholds: Mapping[str, float]) -> dict[str, object]:
    samples = slice_.n_recent + slice_.n_baseline
    if slice_.status == "insufficient" or slice_.recent is None or slice_.baseline is None:
        return {
            "status": "insufficient_sample",
            "recent_brier": None,
            "reference_brier": None,
            "delta": None,
            "threshold": None,
            "samples": samples,
            "n_recent": slice_.n_recent,
            "n_baseline": slice_.n_baseline,
        }
    delta = float(slice_.deltas["brier"]) if slice_.deltas is not None else None
    threshold = float(thresholds["brier"])
    status = "drift" if delta is not None and delta >= threshold else "ok"
    return {
        "status": status,
        "recent_brier": float(slice_.recent["brier"]),
        "reference_brier": float(slice_.baseline["brier"]),
        "delta": delta,
        "threshold": threshold,
        "samples": samples,
        "n_recent": slice_.n_recent,
        "n_baseline": slice_.n_baseline,
    }


def _window(
    *,
    window_days: int,
    baseline_days: int,
    counts: _Counts,
) -> dict[str, object]:
    return {
        "recent_days": window_days,
        "baseline_days": baseline_days,
        "recent_from": counts.recent_from.isoformat(),
        "baseline_from": counts.baseline_from.isoformat(),
    }


def _knobs(
    *,
    window_days: int,
    baseline_days: int,
    min_samples: int,
    thresholds: Optional[Mapping[str, float]],
) -> dict[str, float]:
    """Validate the window knobs up front and return the thresholds in force.

    ``build_drift_report`` validates these too, but the count-only pre-check can
    return before it runs, so a misconfigured window would otherwise be reported
    as a legitimate ``insufficient_sample`` state. The rules are the ones
    ``drift.build_drift_report`` applies: positive integers, known metric names,
    finite non-negative numbers.
    """

    for label, value in (("window_days", window_days), ("baseline_days", baseline_days)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise DriftError(f"{label} must be a positive integer")
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
        raise DriftError("min_samples must be a positive integer")
    configured = dict(DEFAULT_THRESHOLDS)
    for key, threshold in (thresholds or {}).items():
        if key not in METRICS:
            raise DriftError(f"unknown threshold metric: {key}")
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise DriftError(f"threshold {key} must be a number")
        number = float(threshold)
        if not math.isfinite(number) or number < 0.0:
            raise DriftError(f"threshold {key} must be finite and non-negative")
        configured[key] = number
    return configured


def build_dashboard_drift(
    points: Iterable[SettledPoint],
    *,
    as_of: datetime,
    window_days: int = DEFAULT_WINDOW_DAYS,
    baseline_days: int = DEFAULT_BASELINE_DAYS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    thresholds: Optional[Mapping[str, float]] = None,
    skipped_non_probabilistic: int = 0,
    regime_source: str = "caller-supplied",
    regime_version: str = "unversioned",
) -> dict[str, object]:
    """Reshape one drift report into the dashboard's per-horizon/regime block."""

    stamp = _aware(as_of, "as_of")
    source, version = pin_regime_provenance(regime_source, regime_version)
    configured = _knobs(
        window_days=window_days,
        baseline_days=baseline_days,
        min_samples=min_samples,
        thresholds=thresholds,
    )
    rows = list(points)
    counts = _counts(
        rows,
        as_of=stamp,
        window_days=window_days,
        baseline_days=baseline_days,
    )
    window = _window(
        window_days=window_days,
        baseline_days=baseline_days,
        counts=counts,
    )
    if counts.recent < min_samples or counts.baseline < min_samples:
        return {
            "version": DRIFT_DASHBOARD_VERSION,
            "as_of": stamp.isoformat(),
            "window": window,
            "min_samples": min_samples,
            "thresholds": dict(sorted(configured.items())),
            "status": "insufficient_sample",
            "recent_samples": counts.recent,
            "baseline_samples": counts.baseline,
            "skipped_non_probabilistic": skipped_non_probabilistic,
            "regime_source": source,
            "regime_version": version,
            "by_horizon": {},
            "by_regime": {},
            "digest": "",
            "reason": (
                "not enough settled outcomes: "
                f"recent={counts.recent} baseline={counts.baseline} "
                f"need={min_samples} per window"
            ),
        }

    report = build_drift_report(
        rows,
        as_of=stamp,
        window_days=window_days,
        baseline_days=baseline_days,
        min_samples=min_samples,
        thresholds=configured,
        skipped_non_probabilistic=skipped_non_probabilistic,
        regime_source=source,
        regime_version=version,
    )
    by_horizon: dict[str, dict[str, object]] = {}
    by_regime: dict[str, dict[str, object]] = {}
    for slice_ in report.slices:
        if slice_.kind == "horizon":
            by_horizon[slice_.label] = _panel(slice_, report.thresholds)
        elif slice_.kind == "regime":
            by_regime[slice_.label] = _panel(slice_, report.thresholds)

    panels = list(by_horizon.values()) + list(by_regime.values())
    if any(panel["status"] == "drift" for panel in panels):
        status = "drift"
    elif any(panel["status"] == "insufficient_sample" for panel in panels):
        status = "insufficient_sample"
    else:
        status = "ok"
    return {
        "version": DRIFT_DASHBOARD_VERSION,
        "as_of": stamp.isoformat(),
        "window": window,
        "min_samples": min_samples,
        "thresholds": dict(sorted(report.thresholds.items())),
        "status": status,
        "recent_samples": counts.recent,
        "baseline_samples": counts.baseline,
        "skipped_non_probabilistic": report.skipped_non_probabilistic,
        "regime_source": report.regime_source,
        "regime_version": report.regime_version,
        "by_horizon": by_horizon,
        "by_regime": by_regime,
        "digest": report.digest,
        "reason": "",
    }
