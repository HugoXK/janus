"""Time-decayed online probability calibration (#130).

A settled forecast's calibration evidence ages: a model that was well calibrated
two years ago should not outweigh the last quarter. This module fits a weighted
Platt scaling where each sample's weight halves every ``half_life_days``, reports
the effective sample size, and raises a monitoring alarm when the recent cohort's
Brier score is materially worse than the reference cohort.

The fit is still point-in-time: only outcomes resolved at or before ``as_of``
enter, and the decay age is measured backwards from ``as_of``. Nothing is
imputed. A calibration set whose effective size is below ``min_effective`` fails
closed instead of returning a prior dressed up as a calibrated probability.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import numpy as np

ONLINE_CALIBRATION_VERSION = "online-platt-v1"

DEFAULT_HALF_LIFE_DAYS = 90.0
DEFAULT_MIN_EFFECTIVE = 10.0
DEFAULT_DRIFT_WINDOW_DAYS = 180.0
DEFAULT_DRIFT_THRESHOLD = 0.05

#: Ridge strength that centers the fit at the identity map ``a=1, b=0``. It
#: keeps an all-one-class or constant-probability sample from producing an
#: arbitrary slope, and it is small enough not to change a well-supported fit.
DEFAULT_PRIOR_WEIGHT = 1.0

_SECONDS_PER_DAY = 86_400.0


class OnlineCalibrationError(ValueError):
    """Base class for online calibration failures."""


class InvalidOnlineSample(OnlineCalibrationError):
    """A sample, option, or timestamp is malformed."""


class InsufficientOnlineCalibration(OnlineCalibrationError):
    """Too little effective evidence for the requested calibration."""


class OnlineCalibrationFitError(OnlineCalibrationError):
    """The weighted Platt fit did not converge to a finite estimate."""


def _aware(value: Optional[datetime], label: str) -> datetime:
    if value is None:
        raise InvalidOnlineSample(f"{label} must be timezone-aware")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise InvalidOnlineSample(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _positive(value: float, label: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise InvalidOnlineSample(f"{label} must be a positive finite number")
    return number


@dataclass(frozen=True)
class OnlineSample:
    """One settled probability forecast with its resolution time."""

    probability: float
    outcome: int
    resolved_at: datetime
    regime: str = ""
    prediction_id: str = ""

    def __post_init__(self) -> None:
        probability = float(self.probability)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise InvalidOnlineSample("probability must be in [0, 1]")
        if self.outcome not in (0, 1):
            raise InvalidOnlineSample("outcome must be 0 or 1")
        _aware(self.resolved_at, "resolved_at")


def decay_weight(
    resolved_at: datetime, as_of: datetime, half_life_days: float
) -> float:
    """Weight that halves every ``half_life_days`` back from ``as_of``."""

    stamp = _aware(as_of, "as_of")
    resolved = _aware(resolved_at, "resolved_at")
    half_life = _positive(half_life_days, "half_life_days")
    age_days = (stamp - resolved).total_seconds() / _SECONDS_PER_DAY
    if age_days < 0.0:
        raise InvalidOnlineSample("resolved_at must not be after as_of")
    return float(0.5 ** (age_days / half_life))


def _select_as_of(
    samples: Iterable[OnlineSample], as_of: datetime
) -> tuple[list[OnlineSample], int]:
    stamp = _aware(as_of, "as_of")
    kept: list[OnlineSample] = []
    excluded = 0
    for sample in samples:
        resolved = sample.resolved_at.astimezone(timezone.utc)
        if resolved <= stamp:
            kept.append(sample)
        else:
            excluded += 1
    kept.sort(key=lambda item: (item.resolved_at, item.prediction_id))
    return kept, excluded


@dataclass(frozen=True)
class WeightedCalibration:
    """A Platt map fitted on decay-weighted evidence."""

    a: float
    b: float
    samples: int
    effective_samples: float
    weighted_brier_before: float
    weighted_brier_after: float
    prior_weight: float

    def transform(self, probability: float) -> float:
        value = float(probability)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise InvalidOnlineSample("probability must be in [0, 1]")
        z = math.log(min(max(value, 1e-6), 1.0 - 1e-6) / (
            1.0 - min(max(value, 1e-6), 1.0 - 1e-6)
        ))
        return float(1.0 / (1.0 + math.exp(-(self.a * z + self.b))))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": ONLINE_CALIBRATION_VERSION,
            "form": "platt",
            "a": self.a,
            "b": self.b,
            "samples": self.samples,
            "effective_samples": self.effective_samples,
            "weighted_brier_before": self.weighted_brier_before,
            "weighted_brier_after": self.weighted_brier_after,
            "prior_weight": self.prior_weight,
        }


def _logit(probabilities: np.ndarray) -> np.ndarray:
    clipped = np.clip(probabilities, 1e-6, 1.0 - 1e-6)
    return np.log(clipped / (1.0 - clipped))


def _weighted_platt(
    probabilities: np.ndarray,
    outcomes: np.ndarray,
    weights: np.ndarray,
    *,
    prior_weight: float,
) -> tuple[float, float]:
    z = _logit(probabilities)
    design = np.column_stack([z, np.ones_like(z)])
    theta = np.array([1.0, 0.0])
    prior = np.array([1.0, 0.0])
    ridge = np.eye(2) * prior_weight

    def objective(value: np.ndarray) -> float:
        eta = design @ value
        loss = np.sum(weights * (np.logaddexp(0.0, eta) - outcomes * eta))
        penalty = 0.5 * prior_weight * float(np.sum((value - prior) ** 2))
        return float(loss + penalty)

    current = objective(theta)
    for _ in range(200):
        eta = design @ theta
        fitted = 1.0 / (1.0 + np.exp(-np.clip(eta, -50.0, 50.0)))
        gradient = design.T @ (weights * (fitted - outcomes)) + ridge @ (theta - prior)
        curvature = weights * fitted * (1.0 - fitted)
        hessian = (design * curvature[:, None]).T @ design + ridge
        try:
            step = np.linalg.solve(hessian, gradient)
        except np.linalg.LinAlgError as exc:  # pragma: no cover - ridge guards this
            raise OnlineCalibrationFitError("singular weighted Hessian") from exc
        norm = float(np.max(np.abs(step)))
        if norm > 10.0:
            step = step * (10.0 / norm)
        slope = float(gradient @ step)
        scale = 1.0
        candidate = theta - step
        value = objective(candidate)
        # Backtracking keeps a saturated fit (probabilities pinned at 0 or 1)
        # from oscillating between two unconverged points.
        for _ in range(40):
            if value <= current - 1e-4 * scale * slope:
                break
            scale *= 0.5
            candidate = theta - scale * step
            value = objective(candidate)
        theta = candidate
        improvement = current - value
        current = value
        if not np.all(np.isfinite(theta)):
            raise OnlineCalibrationFitError("weighted Platt fit produced non-finite terms")
        if float(np.max(np.abs(scale * step))) < 1e-10:
            return float(theta[0]), float(theta[1])
        if improvement < 1e-14 and float(np.max(np.abs(gradient))) < 1e-8:
            return float(theta[0]), float(theta[1])
    raise OnlineCalibrationFitError("weighted Platt fit did not converge in 200 iterations")


def fit_weighted(
    samples: Iterable[OnlineSample],
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    min_effective: float = DEFAULT_MIN_EFFECTIVE,
    prior_weight: float = DEFAULT_PRIOR_WEIGHT,
) -> WeightedCalibration:
    """Fit a decay-weighted Platt map from samples resolved at or before ``as_of``."""

    stamp = _aware(as_of, "as_of")
    half_life = _positive(half_life_days, "half_life_days")
    minimum = _positive(min_effective, "min_effective")
    ridge = float(prior_weight)
    if not math.isfinite(ridge) or ridge < 0.0:
        raise InvalidOnlineSample("prior_weight must be a non-negative finite number")

    selected, _ = _select_as_of(samples, stamp)
    if not selected:
        raise InsufficientOnlineCalibration("no settled samples at or before as_of")
    weights = np.asarray(
        [decay_weight(sample.resolved_at, stamp, half_life) for sample in selected],
        dtype=float,
    )
    total = float(weights.sum())
    squared = float(np.sum(weights**2))
    if total <= 0.0 or squared <= 0.0:
        raise InsufficientOnlineCalibration("decay weights are all zero")
    effective = total * total / squared
    if effective < minimum:
        raise InsufficientOnlineCalibration(
            f"effective sample size {effective:.2f} is below {minimum:g}; "
            "widen the half-life or add settled forecasts"
        )

    probabilities = np.asarray(
        [sample.probability for sample in selected], dtype=float
    )
    outcomes = np.asarray([float(sample.outcome) for sample in selected], dtype=float)
    a, b = _weighted_platt(
        probabilities, outcomes, weights, prior_weight=ridge
    )
    before = float(np.average((probabilities - outcomes) ** 2, weights=weights))
    fitted = 1.0 / (1.0 + np.exp(-np.clip(a * _logit(probabilities) + b, -50.0, 50.0)))
    after = float(np.average((fitted - outcomes) ** 2, weights=weights))
    return WeightedCalibration(
        a=a,
        b=b,
        samples=len(selected),
        effective_samples=effective,
        weighted_brier_before=before,
        weighted_brier_after=after,
        prior_weight=ridge,
    )


@dataclass(frozen=True)
class RegimeCalibration:
    regime: str
    status: str
    samples: int
    effective_samples: float
    calibration: Optional[WeightedCalibration] = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "regime": self.regime,
            "status": self.status,
            "samples": self.samples,
            "effective_samples": self.effective_samples,
        }
        if self.calibration is None:
            payload["reason"] = self.reason
        else:
            payload["calibration"] = self.calibration.to_dict()
        return payload


@dataclass(frozen=True)
class DriftReport:
    """A cohort comparison used as a monitoring alarm, not a significance test."""

    status: str
    window_days: float
    threshold: float
    recent_samples: int
    reference_samples: int
    recent_brier: Optional[float] = None
    reference_brier: Optional[float] = None
    delta: Optional[float] = None
    alarm: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "window_days": self.window_days,
            "threshold": self.threshold,
            "recent_samples": self.recent_samples,
            "reference_samples": self.reference_samples,
            "recent_brier": self.recent_brier,
            "reference_brier": self.reference_brier,
            "delta": self.delta,
            "alarm": self.alarm,
            "reason": self.reason,
        }


def _mean_brier(samples: list[OnlineSample]) -> float:
    values = [(sample.probability - sample.outcome) ** 2 for sample in samples]
    return float(sum(values) / len(values))


def detect_drift(
    samples: Iterable[OnlineSample],
    *,
    as_of: datetime,
    window_days: float = DEFAULT_DRIFT_WINDOW_DAYS,
    threshold: float = DEFAULT_DRIFT_THRESHOLD,
    min_effective: float = DEFAULT_MIN_EFFECTIVE,
) -> DriftReport:
    """Compare the recent cohort's Brier score with an older reference cohort."""

    stamp = _aware(as_of, "as_of")
    window = _positive(window_days, "window_days")
    minimum = _positive(min_effective, "min_effective")
    limit = float(threshold)
    if not math.isfinite(limit) or limit < 0.0:
        raise InvalidOnlineSample("threshold must be a non-negative finite number")

    selected, _ = _select_as_of(samples, stamp)
    cutoff = stamp - timedelta(days=window)
    recent = [
        sample
        for sample in selected
        if sample.resolved_at.astimezone(timezone.utc) > cutoff
    ]
    reference = [
        sample
        for sample in selected
        if sample.resolved_at.astimezone(timezone.utc) <= cutoff
    ]
    if len(recent) < minimum or len(reference) < minimum:
        missing = []
        if len(recent) < minimum:
            missing.append(f"recent({len(recent)} < {minimum:g})")
        if len(reference) < minimum:
            missing.append(f"reference({len(reference)} < {minimum:g})")
        return DriftReport(
            status="insufficient_cohorts",
            window_days=window,
            threshold=limit,
            recent_samples=len(recent),
            reference_samples=len(reference),
            reason="not enough outcomes in " + ", ".join(missing),
        )

    recent_brier = _mean_brier(recent)
    reference_brier = _mean_brier(reference)
    delta = recent_brier - reference_brier
    return DriftReport(
        status="ok",
        window_days=window,
        threshold=limit,
        recent_samples=len(recent),
        reference_samples=len(reference),
        recent_brier=recent_brier,
        reference_brier=reference_brier,
        delta=delta,
        alarm=delta > limit,
    )


@dataclass(frozen=True)
class OnlineCalibrationReport:
    as_of: datetime
    half_life_days: float
    min_effective: float
    pooled: Optional[WeightedCalibration]
    by_regime: dict[str, RegimeCalibration]
    drift: DriftReport
    samples: int
    excluded_after_as_of: int
    provenance: tuple[str, ...] = ()
    version: str = ONLINE_CALIBRATION_VERSION
    limitations: tuple[str, ...] = field(
        default_factory=lambda: (
            "weights assume calibration drifts smoothly; a sudden break needs the "
            "drift alarm, not a shorter half-life",
            "the drift alarm is a cohort heuristic, not a significance test",
            "the guarantee is calibration on resolved outcomes, not profitability",
        )
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "as_of": self.as_of.isoformat(),
            "half_life_days": self.half_life_days,
            "min_effective": self.min_effective,
            "samples": self.samples,
            "excluded_after_as_of": self.excluded_after_as_of,
            "status": "ok" if self.pooled is not None else "insufficient_data",
            "pooled": self.pooled.to_dict() if self.pooled is not None else None,
            "by_regime": {
                key: value.to_dict() for key, value in self.by_regime.items()
            },
            "drift": self.drift.to_dict(),
            "provenance": {"prediction_ids": list(self.provenance)},
            "limitations": list(self.limitations),
        }


def calibrate_online(
    samples: Iterable[OnlineSample],
    *,
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    min_effective: float = DEFAULT_MIN_EFFECTIVE,
    drift_window_days: float = DEFAULT_DRIFT_WINDOW_DAYS,
    drift_threshold: float = DEFAULT_DRIFT_THRESHOLD,
) -> OnlineCalibrationReport:
    """Fit pooled and regime-specific decayed calibration plus a drift alarm."""

    stamp = _aware(as_of, "as_of")
    # Validate the knobs before the cut. Neither the pooled fit nor any regime
    # fit runs on an empty selection, so an invalid half-life used to be echoed
    # straight back into the report (`half_life_days=-5`) as if it were a real
    # parameter, while `min_effective` was rejected only when a sample survived.
    half_life_days = _positive(half_life_days, "half_life_days")
    min_effective = _positive(min_effective, "min_effective")
    selected, excluded = _select_as_of(samples, stamp)

    pooled: Optional[WeightedCalibration] = None
    if selected:
        try:
            pooled = fit_weighted(
                selected,
                as_of=stamp,
                half_life_days=half_life_days,
                min_effective=min_effective,
            )
        except InsufficientOnlineCalibration:
            pooled = None

    grouped: dict[str, list[OnlineSample]] = {}
    for sample in selected:
        grouped.setdefault(sample.regime or "unclassified", []).append(sample)
    by_regime: dict[str, RegimeCalibration] = {}
    for regime in sorted(grouped):
        group = grouped[regime]
        weights = [
            decay_weight(sample.resolved_at, stamp, half_life_days)
            for sample in group
        ]
        total = sum(weights)
        squared = sum(weight * weight for weight in weights)
        effective = total * total / squared if squared > 0.0 else 0.0
        try:
            calibration = fit_weighted(
                group,
                as_of=stamp,
                half_life_days=half_life_days,
                min_effective=min_effective,
            )
        except InsufficientOnlineCalibration as exc:
            by_regime[regime] = RegimeCalibration(
                regime=regime,
                status="insufficient_data",
                samples=len(group),
                effective_samples=effective,
                reason=str(exc),
            )
            continue
        by_regime[regime] = RegimeCalibration(
            regime=regime,
            status="ok",
            samples=len(group),
            effective_samples=effective,
            calibration=calibration,
        )

    drift = detect_drift(
        selected,
        as_of=stamp,
        window_days=drift_window_days,
        threshold=drift_threshold,
        min_effective=min_effective,
    )
    return OnlineCalibrationReport(
        as_of=stamp,
        half_life_days=float(half_life_days),
        min_effective=float(min_effective),
        pooled=pooled,
        by_regime=by_regime,
        drift=drift,
        samples=len(selected),
        excluded_after_as_of=excluded,
        provenance=tuple(sample.prediction_id for sample in selected),
    )
