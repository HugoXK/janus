"""Rolling calibration drift and reliability regression alerts (#140).

The calibration report answers "how calibrated is the ledger now?". This module
answers the monitoring question: is reliability worse than it was, by regime,
horizon, or persona, and which settled forecasts say so?

Each point is one settled forecast. The recent window is ``(as_of - window,
as_of]`` and the baseline is the equally recent window immediately before it.
Only outcomes realized at or before ``as_of`` are visible. A slice with too few
settled samples in either window is reported as ``insufficient`` rather than
being called stable; if the overall windows lack the minimum, the call raises.

There is no RNG, no wall clock, and no execution path.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

from ..analysis.regime_source import pin_regime_provenance
from .calibration import brier_score, expected_calibration_error, log_loss

DRIFT_VERSION = "calibration-drift-v1"

METRICS = ("brier", "log_loss", "ece")
SLICE_KINDS = ("overall", "regime", "horizon", "persona")

DEFAULT_WINDOW_DAYS = 30
DEFAULT_BASELINE_DAYS = 90
DEFAULT_MIN_SAMPLES = 20
DEFAULT_THRESHOLDS = {"brier": 0.05, "log_loss": 0.10, "ece": 0.05}


class DriftError(ValueError):
    """Base class for calibration-drift failures."""


class InvalidSample(DriftError):
    """A settled point has a malformed probability, outcome, label, or time."""


class DuplicateSample(DriftError):
    """The same prediction id appears twice."""


class InsufficientHistory(DriftError):
    """The overall recent or baseline window has too few settled samples."""


def _aware(value: Any, label: str) -> datetime:
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidSample(f"{label} is not ISO-8601: {value}") from exc
    else:
        raise InvalidSample(f"{label} must be an ISO-8601 string or datetime")
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise InvalidSample(f"{label} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidSample(f"{label} must be a non-empty string")
    return value.strip()


def _label(value: Any, label: str) -> Optional[str]:
    if value is None:
        return None
    return _text(value, label)


def _number(value: Any, label: str, *, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidSample(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise InvalidSample(f"{label} must be in [{low}, {high}]")
    return number


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


@dataclass(frozen=True)
class SettledPoint:
    """One settled probabilistic forecast, with the outcome that settled it."""

    prediction_id: str
    outcome_id: str
    probability: float
    outcome: float
    realized_at: datetime
    source: str
    horizon: Optional[str] = None
    persona: Optional[str] = None
    regime: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "prediction_id", _text(self.prediction_id, "prediction_id")
        )
        object.__setattr__(self, "outcome_id", _text(self.outcome_id, "outcome_id"))
        object.__setattr__(
            self,
            "probability",
            _number(self.probability, "probability", low=0.0, high=1.0),
        )
        object.__setattr__(
            self, "outcome", _number(self.outcome, "outcome", low=0.0, high=1.0)
        )
        if self.outcome not in (0.0, 1.0):
            raise InvalidSample("outcome must be 0 or 1")
        object.__setattr__(
            self,
            "realized_at",
            _aware(self.realized_at, "realized_at"),
        )
        object.__setattr__(self, "source", _text(self.source, "source"))
        object.__setattr__(self, "horizon", _label(self.horizon, "horizon"))
        object.__setattr__(self, "persona", _label(self.persona, "persona"))
        object.__setattr__(self, "regime", _label(self.regime, "regime"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "prediction_id": self.prediction_id,
            "outcome_id": self.outcome_id,
            "probability": self.probability,
            "outcome": self.outcome,
            "realized_at": self.realized_at.isoformat(),
            "source": self.source,
        }


@dataclass(frozen=True)
class DriftAlert:
    slice_kind: str
    slice_label: str
    metric: str
    baseline: float
    recent: float
    delta: float
    threshold: float
    n_recent: int
    n_baseline: int
    recent_samples: tuple[SettledPoint, ...]
    baseline_samples: tuple[SettledPoint, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "slice": {"kind": self.slice_kind, "label": self.slice_label},
            "metric": self.metric,
            "baseline": self.baseline,
            "recent": self.recent,
            "delta": self.delta,
            "threshold": self.threshold,
            "n_recent": self.n_recent,
            "n_baseline": self.n_baseline,
            "recent_samples": [item.to_dict() for item in self.recent_samples],
            "baseline_samples": [item.to_dict() for item in self.baseline_samples],
        }


@dataclass(frozen=True)
class DriftSlice:
    kind: str
    label: str
    n_recent: int
    n_baseline: int
    recent: Optional[dict[str, float]]
    baseline: Optional[dict[str, float]]
    deltas: Optional[dict[str, float]]
    alerts: tuple[DriftAlert, ...]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "n_recent": self.n_recent,
            "n_baseline": self.n_baseline,
            "recent": self.recent,
            "baseline": self.baseline,
            "deltas": self.deltas,
            "alerts": [item.to_dict() for item in self.alerts],
            "status": self.status,
        }


@dataclass(frozen=True)
class DriftReport:
    as_of: datetime
    recent_from: datetime
    baseline_from: datetime
    baseline_to: datetime
    window_days: int
    baseline_days: int
    min_samples: int
    thresholds: dict[str, float]
    slices: tuple[DriftSlice, ...]
    alerts: tuple[DriftAlert, ...]
    excluded_after_as_of: int
    excluded_before_baseline: int
    missing_regime: int
    skipped_non_probabilistic: int = 0
    regime_source: str = "caller-supplied"
    regime_version: str = "unversioned"
    version: str = DRIFT_VERSION
    digest: str = ""

    @property
    def status(self) -> str:
        if self.alerts:
            return "degraded"
        if any(item.status == "insufficient" for item in self.slices):
            return "partial"
        return "stable"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "as_of": self.as_of.isoformat(),
            "window": {
                "recent_days": self.window_days,
                "baseline_days": self.baseline_days,
                "recent_from": self.recent_from.isoformat(),
                "baseline_from": self.baseline_from.isoformat(),
                "baseline_to": self.baseline_to.isoformat(),
            },
            "min_samples": self.min_samples,
            "thresholds": dict(sorted(self.thresholds.items())),
            "status": self.status,
            "regime_source": self.regime_source,
            "regime_version": self.regime_version,
            "alerts": [item.to_dict() for item in self.alerts],
            "slices": [item.to_dict() for item in self.slices],
            "insufficient": [
                {
                    "kind": item.kind,
                    "label": item.label,
                    "n_recent": item.n_recent,
                    "n_baseline": item.n_baseline,
                }
                for item in self.slices
                if item.status == "insufficient"
            ],
            "excluded_after_as_of": self.excluded_after_as_of,
            "excluded_before_baseline": self.excluded_before_baseline,
            "missing_regime": self.missing_regime,
            "skipped_non_probabilistic": self.skipped_non_probabilistic,
            "digest": self.digest,
            "limitations": [
                "a drift alert compares two windows of settled forecasts; it "
                "does not establish the cause of the change",
                "a stable slice is not a guarantee of future reliability",
                "regime labels are caller-supplied because the ledger does not "
                "store a regime on each prediction",
                f"regime source {self.regime_source!r} version "
                f"{self.regime_version!r} defines the slices; a relabel changes "
                "which cohort each forecast belongs to",
                "research monitoring only; no execution path",
            ],
        }


def _metrics(points: Iterable[SettledPoint]) -> Optional[dict[str, float | int]]:
    rows = list(points)
    if not rows:
        return None
    probabilities = [item.probability for item in rows]
    outcomes = [item.outcome for item in rows]
    return {
        "n": len(rows),
        "brier": brier_score(probabilities, outcomes),
        "log_loss": log_loss(probabilities, outcomes),
        "ece": expected_calibration_error(probabilities, outcomes),
    }


def _sort_samples(points: Iterable[SettledPoint]) -> tuple[SettledPoint, ...]:
    """Newest settlement first, with the prediction id breaking ties.

    An alert cites the most recent evidence first. The two-pass stable sort
    keeps the id tie-break ascending while the timestamp is descending.
    """

    by_id = sorted(points, key=lambda item: item.prediction_id)
    return tuple(sorted(by_id, key=lambda item: item.realized_at, reverse=True))


def _bucket(
    points: Iterable[SettledPoint], kind: str
) -> dict[str, list[SettledPoint]]:
    rows = list(points)
    if kind == "overall":
        return {"all": rows}
    if kind == "regime":
        field = "regime"
    elif kind == "horizon":
        field = "horizon"
    else:
        field = "persona"
    grouped: dict[str, list[SettledPoint]] = {}
    for point in rows:
        label = getattr(point, field)
        if label is None:
            continue
        grouped.setdefault(label, []).append(point)
    return grouped


def build_drift_report(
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
) -> DriftReport:
    """Compare the recent window with the preceding baseline at ``as_of``."""

    stamp = _aware(as_of, "as_of")
    source, version = pin_regime_provenance(regime_source, regime_version)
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

    recent_from = stamp - timedelta(days=window_days)
    baseline_to = recent_from
    baseline_from = recent_from - timedelta(days=baseline_days)

    seen: set[str] = set()
    recent: list[SettledPoint] = []
    baseline: list[SettledPoint] = []
    excluded_after = 0
    excluded_before = 0
    for point in points:
        if point.prediction_id in seen:
            raise DuplicateSample(f"duplicate prediction id: {point.prediction_id}")
        seen.add(point.prediction_id)
        if point.realized_at > stamp:
            excluded_after += 1
            continue
        if point.realized_at <= baseline_from:
            excluded_before += 1
            continue
        if point.realized_at > recent_from:
            recent.append(point)
        else:
            baseline.append(point)

    if len(recent) < min_samples or len(baseline) < min_samples:
        raise InsufficientHistory(
            "insufficient settled history: recent="
            f"{len(recent)} baseline={len(baseline)} need={min_samples} per window"
        )

    slices: list[DriftSlice] = []
    alerts: list[DriftAlert] = []
    for kind in SLICE_KINDS:
        recent_groups = _bucket(recent, kind)
        baseline_groups = _bucket(baseline, kind)
        for label in sorted(set(recent_groups) | set(baseline_groups)):
            recent_rows = _sort_samples(recent_groups.get(label, []))
            baseline_rows = _sort_samples(baseline_groups.get(label, []))
            recent_metrics = _metrics(recent_rows)
            baseline_metrics = _metrics(baseline_rows)
            deltas: Optional[dict[str, float]] = None
            slice_alerts: list[DriftAlert] = []
            if len(recent_rows) < min_samples or len(baseline_rows) < min_samples:
                status = "insufficient"
            else:
                if recent_metrics is None or baseline_metrics is None:  # pragma: no cover
                    raise RuntimeError("drift metrics missing despite enough samples")
                deltas = {
                    metric: recent_metrics[metric] - baseline_metrics[metric]
                    for metric in METRICS
                }
                for metric in METRICS:
                    delta = deltas[metric]
                    if delta >= configured[metric]:
                        slice_alerts.append(
                            DriftAlert(
                                slice_kind=kind,
                                slice_label=label,
                                metric=metric,
                                baseline=baseline_metrics[metric],
                                recent=recent_metrics[metric],
                                delta=delta,
                                threshold=configured[metric],
                                n_recent=len(recent_rows),
                                n_baseline=len(baseline_rows),
                                recent_samples=recent_rows,
                                baseline_samples=baseline_rows,
                            )
                        )
                status = "alert" if slice_alerts else "ok"
            alerts.extend(slice_alerts)
            slices.append(
                DriftSlice(
                    kind=kind,
                    label=label,
                    n_recent=len(recent_rows),
                    n_baseline=len(baseline_rows),
                    recent=recent_metrics,
                    baseline=baseline_metrics,
                    deltas=deltas,
                    alerts=tuple(slice_alerts),
                    status=status,
                )
            )

    kind_order = {kind: index for index, kind in enumerate(SLICE_KINDS)}
    metric_order = {metric: index for index, metric in enumerate(METRICS)}
    alerts.sort(
        key=lambda item: (
            kind_order[item.slice_kind],
            item.slice_label,
            metric_order[item.metric],
        )
    )

    content = {
        "version": DRIFT_VERSION,
        "as_of": stamp.isoformat(),
        "window_days": window_days,
        "baseline_days": baseline_days,
        "min_samples": min_samples,
        "thresholds": dict(sorted(configured.items())),
        "slices": [item.to_dict() for item in slices],
        "excluded_after_as_of": excluded_after,
        "excluded_before_baseline": excluded_before,
        "skipped_non_probabilistic": skipped_non_probabilistic,
        "regime_source": source,
        "regime_version": version,
    }
    digest = hashlib.sha256(_canonical(content)).hexdigest()
    return DriftReport(
        as_of=stamp,
        recent_from=recent_from,
        baseline_from=baseline_from,
        baseline_to=baseline_to,
        window_days=window_days,
        baseline_days=baseline_days,
        min_samples=min_samples,
        thresholds=configured,
        slices=tuple(slices),
        alerts=tuple(alerts),
        excluded_after_as_of=excluded_after,
        excluded_before_baseline=excluded_before,
        missing_regime=sum(1 for item in recent + baseline if item.regime is None),
        skipped_non_probabilistic=skipped_non_probabilistic,
        regime_source=source,
        regime_version=version,
        digest=digest,
    )
