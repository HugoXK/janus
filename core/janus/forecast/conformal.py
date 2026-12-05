"""Split-conformal prediction for direction and return intervals.

The calibration is distribution-free and finite-sample: a calibration set of
``n`` resolved predictions produces a prediction set/interval whose marginal
coverage is at least ``1 - alpha`` on exchangeable future data. That assumption
is the limitation: resolved predictions from different regimes are not
exchangeable, so the report also shows empirical coverage per horizon/regime on
a held-out evaluation slice.

The calibration never looks past ``as_of``: samples without a resolution time,
or resolved after ``as_of``, are rejected/excluded explicitly.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

CONFORMAL_VERSION = "conformal-v1"

#: The smallest calibration set that keeps ``alpha`` meaningful. Anything
#: smaller fails closed instead of returning a weak bound.
DEFAULT_MIN_SAMPLES = 20


class ConformalError(ValueError):
    """Base class for conformal calibration failures."""


class InvalidConformalInput(ConformalError):
    """A sample, alpha, or evaluation set is malformed."""


class InsufficientCalibration(ConformalError):
    """There are not enough calibration samples for the requested alpha."""


def _aware(value: Optional[datetime], label: str) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise InvalidConformalInput(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _alpha(value: float) -> float:
    alpha = float(value)
    if not 0.0 < alpha < 1.0:
        raise InvalidConformalInput("alpha must be strictly between 0 and 1")
    return alpha


@dataclass(frozen=True)
class DirectionSample:
    """One resolved P(up) forecast used for calibration or evaluation."""

    probability_up: float
    outcome: int
    horizon: str = ""
    regime: str = ""
    prediction_id: str = ""
    resolved_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        probability = float(self.probability_up)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise InvalidConformalInput("probability_up must be in [0, 1]")
        if self.outcome not in (0, 1):
            raise InvalidConformalInput("outcome must be 0 or 1")
        _aware(self.resolved_at, "resolved_at")


@dataclass(frozen=True)
class IntervalSample:
    """One resolved point forecast and its realized value."""

    point: float
    actual: float
    horizon: str = ""
    regime: str = ""
    prediction_id: str = ""
    resolved_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not math.isfinite(float(self.point)) or not math.isfinite(
            float(self.actual)
        ):
            raise InvalidConformalInput("point and actual must be finite")
        _aware(self.resolved_at, "resolved_at")


def _filter_as_of(
    samples: Iterable[Any], as_of: Optional[datetime], label: str
) -> list[Any]:
    if as_of is None:
        return list(samples)
    stamp = _aware(as_of, "as_of")
    if stamp is None:  # pragma: no cover - the None case returned above
        raise InvalidConformalInput(f"{label}: as_of is not a usable timestamp")
    kept: list[Any] = []
    for sample in samples:
        if sample.resolved_at is None:
            raise InvalidConformalInput(
                f"{label} sample {sample.prediction_id or '?'} has no resolved_at; "
                "an as-of calibration cannot place it in time"
            )
        if sample.resolved_at.astimezone(timezone.utc) <= stamp:
            kept.append(sample)
    return kept


@dataclass(frozen=True)
class DirectionCalibration:
    """Calibration scores for a split-conformal binary classifier."""

    alpha: float
    scores: tuple[float, ...]
    version: str = CONFORMAL_VERSION

    @property
    def n(self) -> int:
        return len(self.scores)

    def predict(self, probability_up: float) -> dict[str, Any]:
        """Return the prediction set and each label's conformal p-value."""

        probability = float(probability_up)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            raise InvalidConformalInput("probability_up must be in [0, 1]")
        candidate_scores = {0: probability, 1: 1.0 - probability}
        p_values = {
            label: (1.0 + (self.n - bisect_left(self.scores, score))) / (self.n + 1.0)
            for label, score in candidate_scores.items()
        }
        labels = tuple(label for label in (0, 1) if p_values[label] > self.alpha)
        return {
            "alpha": self.alpha,
            "coverage_level": 1.0 - self.alpha,
            "labels": list(labels),
            "p_values": {str(label): p_values[label] for label in (0, 1)},
            "calibration_size": self.n,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "alpha": self.alpha,
            "coverage_level": 1.0 - self.alpha,
            "n": self.n,
            "scores": list(self.scores),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DirectionCalibration":
        if payload.get("version") != CONFORMAL_VERSION:
            raise InvalidConformalInput("unsupported conformal calibration version")
        return cls(
            alpha=_alpha(payload["alpha"]),
            scores=tuple(float(value) for value in payload["scores"]),
        )


@dataclass(frozen=True)
class IntervalCalibration:
    """Symmetric split-conformal interval from absolute residuals."""

    alpha: float
    residuals: tuple[float, ...]
    half_width: float
    version: str = CONFORMAL_VERSION

    @property
    def n(self) -> int:
        return len(self.residuals)

    def predict(self, point: float) -> dict[str, Any]:
        center = float(point)
        if not math.isfinite(center):
            raise InvalidConformalInput("point must be finite")
        return {
            "alpha": self.alpha,
            "coverage_level": 1.0 - self.alpha,
            "point": center,
            "lower": center - self.half_width,
            "upper": center + self.half_width,
            "calibration_size": self.n,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "alpha": self.alpha,
            "coverage_level": 1.0 - self.alpha,
            "n": self.n,
            "half_width": self.half_width,
            "residuals": list(self.residuals),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "IntervalCalibration":
        if payload.get("version") != CONFORMAL_VERSION:
            raise InvalidConformalInput("unsupported conformal calibration version")
        return cls(
            alpha=_alpha(payload["alpha"]),
            residuals=tuple(float(value) for value in payload["residuals"]),
            half_width=float(payload["half_width"]),
        )


def _check_size(samples: list[Any], alpha: float, min_samples: int) -> None:
    if min_samples < 1:
        raise InvalidConformalInput("min_samples must be positive")
    if len(samples) < min_samples:
        raise InsufficientCalibration(
            f"{len(samples)} calibration samples; need at least {min_samples}"
        )
    # Split conformal needs k = ceil((n + 1)(1 - alpha)) <= n, otherwise the
    # only finite-sample-valid interval is unbounded.
    required = math.ceil((len(samples) + 1) * (1.0 - alpha))
    if required > len(samples):
        raise InsufficientCalibration(
            f"alpha={alpha} needs more than {len(samples)} calibration samples"
        )


def fit_direction(
    samples: Iterable[DirectionSample],
    *,
    alpha: float = 0.1,
    as_of: Optional[datetime] = None,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> DirectionCalibration:
    """Fit a split-conformal classifier from resolved P(up) forecasts."""

    level = _alpha(alpha)
    selected = _filter_as_of(samples, as_of, "direction")
    _check_size(selected, level, min_samples)
    scores = sorted(1.0 - sample.probability_up if sample.outcome == 1 else sample.probability_up for sample in selected)
    return DirectionCalibration(alpha=level, scores=tuple(scores))


def fit_interval(
    samples: Iterable[IntervalSample],
    *,
    alpha: float = 0.1,
    as_of: Optional[datetime] = None,
    min_samples: int = DEFAULT_MIN_SAMPLES,
) -> IntervalCalibration:
    """Fit a symmetric split-conformal interval from absolute residuals."""

    level = _alpha(alpha)
    selected = _filter_as_of(samples, as_of, "interval")
    _check_size(selected, level, min_samples)
    residuals = sorted(
        abs(sample.actual - sample.point) for sample in selected
    )
    required = math.ceil((len(residuals) + 1) * (1.0 - level))
    half_width = residuals[required - 1]
    return IntervalCalibration(
        alpha=level, residuals=tuple(residuals), half_width=half_width
    )


@dataclass(frozen=True)
class SliceCoverage:
    n: int
    covered: int
    coverage: float

    def to_dict(self) -> dict[str, Any]:
        return {"n": self.n, "covered": self.covered, "coverage": self.coverage}


@dataclass(frozen=True)
class CoverageReport:
    n: int
    covered: int
    coverage: float
    by_horizon: dict[str, SliceCoverage]
    by_regime: dict[str, SliceCoverage]

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "covered": self.covered,
            "coverage": self.coverage,
            "by_horizon": {
                key: value.to_dict() for key, value in self.by_horizon.items()
            },
            "by_regime": {
                key: value.to_dict() for key, value in self.by_regime.items()
            },
        }


def _coverage(
    covered: list[bool], horizons: list[str], regimes: list[str]
) -> CoverageReport:
    if not covered:
        raise InvalidConformalInput("no evaluation samples")

    def _slice(values: Iterable[bool]) -> SliceCoverage:
        items = list(values)
        hit = sum(1 for value in items if value)
        return SliceCoverage(n=len(items), covered=hit, coverage=hit / len(items))

    def _group(keys: list[str], values: list[bool]) -> dict[str, SliceCoverage]:
        groups: dict[str, list[bool]] = {}
        for key, value in zip(keys, values):
            groups.setdefault(key or "unclassified", []).append(value)
        return {key: _slice(groups[key]) for key in sorted(groups)}

    hit = sum(1 for value in covered if value)
    return CoverageReport(
        n=len(covered),
        covered=hit,
        coverage=hit / len(covered),
        by_horizon=_group(horizons, covered),
        by_regime=_group(regimes, covered),
    )


def evaluate_direction(
    calibration: DirectionCalibration,
    samples: Iterable[DirectionSample],
) -> CoverageReport:
    """Empirical coverage on a held-out evaluation slice."""

    selected = list(samples)
    flags = [
        sample.outcome
        in calibration.predict(sample.probability_up)["labels"]
        for sample in selected
    ]
    return _coverage(
        flags,
        [sample.horizon for sample in selected],
        [sample.regime for sample in selected],
    )


def evaluate_interval(
    calibration: IntervalCalibration,
    samples: Iterable[IntervalSample],
) -> CoverageReport:
    """Empirical coverage of the conformal interval on a held-out slice."""

    selected = list(samples)
    flags = []
    for sample in selected:
        interval = calibration.predict(sample.point)
        flags.append(interval["lower"] <= sample.actual <= interval["upper"])
    return _coverage(
        flags,
        [sample.horizon for sample in selected],
        [sample.regime for sample in selected],
    )


def split_samples(
    samples: Iterable[Any],
    *,
    min_calibration: int = DEFAULT_MIN_SAMPLES,
    min_evaluation: int = 10,
) -> tuple[list[Any], list[Any]]:
    """Split an ordered sample list into calibration and evaluation slices.

    The first ``n - evaluation`` samples calibrate and the remainder evaluate.
    Both minimums are enforced, so a short history fails closed instead of
    reporting coverage from the calibration set.
    """

    ordered = list(samples)
    if min_calibration < 1 or min_evaluation < 1:
        raise InvalidConformalInput(
            "min_calibration and min_evaluation must be positive"
        )
    if len(ordered) < min_calibration + min_evaluation:
        raise InsufficientCalibration(
            f"{len(ordered)} samples; need at least "
            f"{min_calibration + min_evaluation} "
            f"({min_calibration} calibration + {min_evaluation} evaluation)"
        )
    evaluation_size = max(min_evaluation, len(ordered) // 3)
    evaluation_size = min(evaluation_size, len(ordered) - min_calibration)
    cut = len(ordered) - evaluation_size
    return ordered[:cut], ordered[cut:]
