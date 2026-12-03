"""Manual recalibration that pins one auditable calibrator version (#42).

The dashboard can say "the recent cohort is worse" (`forecast/drift_dashboard.py`)
but an operator still needs to act on it deliberately. This module builds one
calibrator version from a stated sample window: the digest covers the window,
the evidence (prediction ids, probabilities, outcomes, settlement times), and the
fitted Platt map, so the same inputs reproduce the same digest and different
samples produce a different version instead of mutating the old one.

Nothing is written here. The caller hands the version to the store, whose
append-only table makes the write the only mutation.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from .online_calibration import (
    DEFAULT_HALF_LIFE_DAYS,
    DEFAULT_MIN_EFFECTIVE,
    InsufficientOnlineCalibration,
    OnlineSample,
    _aware,
    fit_weighted,
)

RECALIBRATION_VERSION = "calibration-recalibrate-v1"
DEFAULT_WINDOW_DAYS = 180
DEFAULT_MIN_SAMPLES = 20
#: A window wider than a century cannot be meaningfully settled. The width is
#: bounded here and the lower end is bounded at use: a window that would start
#: before ``datetime.min`` is refused as a typed ``RecalibrationError`` instead
#: of raising ``OverflowError``.
MAX_WINDOW_DAYS = 36500


class RecalibrationError(ValueError):
    """Base class for manual recalibration failures."""


class InsufficientRecalibration(RecalibrationError):
    """The window holds too little settled evidence to pin a version."""


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


@dataclass(frozen=True)
class CalibrationVersion:
    """One pinned calibrator version and the sample window that produced it."""

    digest: str
    as_of: datetime
    window_start: datetime
    window_days: int
    samples: int
    prediction_ids: tuple[str, ...]
    half_life_days: float
    min_effective: float
    effective_samples: float
    a: float
    b: float
    version: str = RECALIBRATION_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "digest": self.digest,
            "as_of": self.as_of.isoformat(),
            "window_start": self.window_start.isoformat(),
            "window_days": self.window_days,
            "samples": self.samples,
            "prediction_ids": list(self.prediction_ids),
            "half_life_days": self.half_life_days,
            "min_effective": self.min_effective,
            "effective_samples": self.effective_samples,
            "calibrator": {"version": "platt-v1", "a": self.a, "b": self.b},
        }


def build_calibration_version(
    samples: Iterable[OnlineSample],
    *,
    as_of: datetime,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    min_effective: float = DEFAULT_MIN_EFFECTIVE,
) -> CalibrationVersion:
    """Fit and fingerprint one calibrator version from the stated window.

    The window is ``(as_of - window_days, as_of]`` on ``resolved_at``: both edges
    are point-in-time, so a recalibration run can be replayed from the ledger.
    """

    stamp = _aware(as_of, "as_of")
    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 1:
        raise RecalibrationError("window_days must be a positive integer")
    if window_days > MAX_WINDOW_DAYS:
        raise RecalibrationError(
            f"window_days must be at most {MAX_WINDOW_DAYS}"
        )
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
        raise RecalibrationError("min_samples must be a positive integer")
    for label, value in (("half_life_days", half_life_days), ("min_effective", min_effective)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RecalibrationError(f"{label} must be a number")
        number = float(value)
        if not math.isfinite(number) or number <= 0.0:
            raise RecalibrationError(f"{label} must be finite and positive")

    try:
        window_start = stamp - timedelta(days=window_days)
    except OverflowError as exc:
        raise RecalibrationError(
            "as_of is too early for the window: "
            f"{stamp.isoformat()} minus {window_days} days underflows datetime.min"
        ) from exc
    selected: list[OnlineSample] = []
    seen: set[str] = set()
    for sample in samples:
        if sample.resolved_at <= window_start or sample.resolved_at > stamp:
            continue
        if sample.prediction_id:
            if sample.prediction_id in seen:
                raise RecalibrationError(
                    f"duplicate prediction id: {sample.prediction_id}"
                )
            seen.add(sample.prediction_id)
        selected.append(sample)
    selected.sort(key=lambda item: (item.resolved_at, item.prediction_id))
    if len(selected) < min_samples:
        raise InsufficientRecalibration(
            "insufficient_sample: "
            f"samples={len(selected)} needs={min_samples} "
            f"window_start={window_start.isoformat()}"
        )
    try:
        fitted = fit_weighted(
            selected,
            as_of=stamp,
            half_life_days=half_life_days,
            min_effective=min_effective,
        )
    except InsufficientOnlineCalibration as exc:
        raise InsufficientRecalibration(f"insufficient_sample: {exc}") from exc

    content = {
        "version": RECALIBRATION_VERSION,
        "as_of": stamp.isoformat(),
        "window_start": window_start.isoformat(),
        "window_days": window_days,
        "half_life_days": float(half_life_days),
        "min_effective": float(min_effective),
        "effective_samples": float(fitted.effective_samples),
        "samples": [
            {
                "prediction_id": sample.prediction_id,
                "probability": float(sample.probability),
                "outcome": int(sample.outcome),
                "resolved_at": sample.resolved_at.isoformat(),
            }
            for sample in selected
        ],
        "calibrator": {"version": "platt-v1", "a": float(fitted.a), "b": float(fitted.b)},
    }
    digest = hashlib.sha256(_canonical(content)).hexdigest()
    return CalibrationVersion(
        digest=digest,
        as_of=stamp,
        window_start=window_start,
        window_days=window_days,
        samples=len(selected),
        prediction_ids=tuple(sample.prediction_id for sample in selected),
        half_life_days=float(half_life_days),
        min_effective=float(min_effective),
        effective_samples=float(fitted.effective_samples),
        a=float(fitted.a),
        b=float(fitted.b),
    )
