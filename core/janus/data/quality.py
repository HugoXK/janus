from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Optional

from ..memory.models import Observation, ObservationKind

# A close/reverse split is recognizable when the adjacent-close ratio lands on
# one of these factors. A move inside ``SPLIT_RATIO_TOLERANCE`` of a factor is
# reported; everything else is treated as an ordinary price move.
SPLIT_RATIOS = (1.5, 2.0, 3.0, 4.0, 5.0, 10.0, 20.0, 100.0)
SPLIT_RATIO_TOLERANCE = 0.02

# Tiingo rows carry ``splitFactor`` and ``divCash``. A dividend recorded as a
# price is a row whose only price is the dividend itself: no close, or a close
# equal to the dividend cash.
DIVIDEND_EQUALITY_TOLERANCE = 1e-9

# Outliers use a robust z-score over the entity's own trailing window. The
# median absolute deviation is scaled by 1.4826 so the scale is comparable to a
# standard deviation for normal data.
OUTLIER_WINDOW = 20
OUTLIER_MIN_SAMPLE = 10
OUTLIER_MAD_THRESHOLD = 3.5
MAD_SCALE = 1.4826

#: How far ``published_at`` may sit after ``observed_at`` before the pair is
#: reported as clock skew. Between plausible publisher clock drift and our own
#: ingest latency; move this constant rather than a literal at the call site.
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)

CLOCK_CODES = ("tz_naive_timestamp", "published_after_ingest", "future_timestamp")


def _is_naive(value: Optional[datetime]) -> bool:
    return value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None)


@dataclass(frozen=True)
class QualityIssue:
    code: str
    severity: str
    message: str
    observation_id: str
    source: str = ""
    entity_id: str = ""


@dataclass(frozen=True)
class QualityReport:
    checked: int
    issues: tuple[QualityIssue, ...]

    @property
    def errors(self) -> tuple[QualityIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warnings(self) -> tuple[QualityIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors


def check_observations(
    observations: list[Observation],
    *,
    as_of: Optional[datetime] = None,
    max_age_days: int = 7,
) -> QualityReport:
    """Fail closed on provenance and price errors; warn on stale feeds."""

    issues: list[QualityIssue] = []
    clock_issues: list[QualityIssue] = []
    seen: set[str] = set()
    latest_prices: dict[str, datetime] = {}

    for observation in observations:
        published_naive = _is_naive(observation.published_at)

        if observation.id in seen:
            issues.append(
                QualityIssue(
                    code="duplicate_id",
                    severity="error",
                    message=f"duplicate observation id {observation.id}",
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )
        seen.add(observation.id)

        if not observation.source or not observation.raw_hash:
            issues.append(
                QualityIssue(
                    code="missing_provenance",
                    severity="error",
                    message="source or raw_hash is missing",
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )

        if published_naive:
            clock_issues.append(
                QualityIssue(
                    code="tz_naive_timestamp",
                    severity="error",
                    message=(
                        "published_at is timezone-naive, so its as-of boundary cannot be trusted"
                    ),
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )
        elif _is_naive(observation.observed_at):
            clock_issues.append(
                QualityIssue(
                    code="tz_naive_timestamp",
                    severity="error",
                    message=(
                        "observed_at is timezone-naive, so the ingest clock cannot be trusted"
                    ),
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )
        elif observation.observed_at is not None:
            skew = observation.published_at - observation.observed_at
            if skew > CLOCK_SKEW_TOLERANCE:
                clock_issues.append(
                    QualityIssue(
                        code="published_after_ingest",
                        severity="warning",
                        message=(
                            f"published_at is {skew} after observed_at "
                            f"({observation.published_at.isoformat()} > "
                            f"{observation.observed_at.isoformat()}), "
                            f"tolerance {CLOCK_SKEW_TOLERANCE}"
                        ),
                        observation_id=observation.id,
                        source=observation.source,
                        entity_id=observation.entity_id,
                    )
                )

        if as_of is not None and not published_naive and observation.published_at > as_of:
            clock_issues.append(
                QualityIssue(
                    code="future_timestamp",
                    severity="error",
                    message="published_at is after the as-of time",
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )

        if observation.kind is ObservationKind.price:
            previous = latest_prices.get(observation.entity_id)
            if not published_naive and (previous is None or observation.published_at > previous):
                latest_prices[observation.entity_id] = observation.published_at
            close = observation.value.get("close")
            if close is None:
                issues.append(
                    QualityIssue(
                        code="missing_price",
                        severity="warning",
                        message="price observation has no numeric close",
                        observation_id=observation.id,
                        source=observation.source,
                        entity_id=observation.entity_id,
                    )
                )
                continue
            try:
                value = float(close)
            except (TypeError, ValueError):
                issues.append(
                    QualityIssue(
                        code="missing_price",
                        severity="warning",
                        message="price observation has no numeric close",
                        observation_id=observation.id,
                        source=observation.source,
                        entity_id=observation.entity_id,
                    )
                )
                continue
            if value <= 0:
                issues.append(
                    QualityIssue(
                        code="non_positive_price",
                        severity="error",
                        message=f"close is not positive: {value}",
                        observation_id=observation.id,
                        source=observation.source,
                        entity_id=observation.entity_id,
                    )
                )

    if as_of is not None:
        cutoff = as_of - timedelta(days=max_age_days)
        for entity_id, latest in latest_prices.items():
            if latest < cutoff:
                issues.append(
                    QualityIssue(
                        code="stale_feed",
                        severity="warning",
                        message=(
                            f"latest price for {entity_id} is older than "
                            f"{max_age_days} days ({latest.isoformat()})"
                        ),
                        observation_id=entity_id,
                    )
                )

    # The clock family is sorted on its own and appended, so the order the other
    # codes have always come out in does not move for public `janus quality` output.
    clock_issues.sort(
        key=lambda issue: (
            issue.source,
            issue.entity_id,
            issue.code,
            issue.observation_id,
        )
    )
    issues.extend(clock_issues)

    price_issues = [
        *_split_issues(observations),
        *_dividend_issues(observations),
        *_outlier_issues(observations),
    ]
    price_issues.sort(
        key=lambda issue: (
            issue.source,
            issue.entity_id,
            issue.code,
            issue.observation_id,
            issue.message,
        )
    )
    issues.extend(price_issues)

    return QualityReport(checked=len(observations), issues=tuple(issues))


@dataclass(frozen=True)
class _PricePoint:
    observation: Observation
    close: Optional[float]
    split_factor: Optional[float]
    dividend: Optional[float]

    @property
    def day(self) -> date:
        return self.observation.published_at.date()


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _price_groups(
    observations: Iterable[Observation],
) -> dict[tuple[str, str], list[_PricePoint]]:
    groups: dict[tuple[str, str], list[_PricePoint]] = {}
    for observation in observations:
        if observation.kind is not ObservationKind.price:
            continue
        payload = observation.value
        groups.setdefault((observation.source, observation.entity_id), []).append(
            _PricePoint(
                observation=observation,
                close=_number(payload.get("close")),
                split_factor=_number(payload.get("splitFactor")),
                dividend=_number(payload.get("divCash"))
                if payload.get("divCash") is not None
                else _number(payload.get("dividend")),
            )
        )
    for points in groups.values():
        points.sort(key=lambda point: (point.observation.published_at, point.observation.id))
    return groups


def _declared_split(point: _PricePoint) -> bool:
    return point.split_factor is not None and abs(point.split_factor - 1.0) > 1e-9


def _match_split(ratio: float) -> Optional[float]:
    for candidate in SPLIT_RATIOS:
        if abs(ratio / candidate - 1.0) <= SPLIT_RATIO_TOLERANCE:
            return candidate
        if abs(ratio * candidate - 1.0) <= SPLIT_RATIO_TOLERANCE:
            return 1.0 / candidate
    return None


def _split_issues(observations: Iterable[Observation]) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    for (source, entity_id), points in _price_groups(observations).items():
        declared = {
            point.day for point in points if _declared_split(point) and point.close is not None
        }
        for previous, current in zip(points, points[1:]):
            if previous.close is None or current.close is None:
                continue
            ratio = previous.close / current.close
            factor = _match_split(ratio)
            if factor is None:
                continue
            if previous.day in declared or current.day in declared:
                continue
            issues.append(
                QualityIssue(
                    code="unadjusted_split",
                    severity="warning",
                    message=(
                        f"{entity_id} close {previous.close:g} -> "
                        f"{current.close:g} between {previous.day.isoformat()} and "
                        f"{current.day.isoformat()} matches a {factor:g}x split, "
                        f"but no splitFactor was recorded"
                    ),
                    observation_id=current.observation.id,
                    source=source,
                    entity_id=entity_id,
                )
            )
    return issues


def _dividend_issues(observations: Iterable[Observation]) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    for (source, entity_id), points in _price_groups(observations).items():
        dividends = [point for point in points if (point.dividend or 0.0) > 0.0]
        genuine = [
            point
            for point in dividends
            if point.close is not None
            and point.dividend is not None
            and point.close > 0.0
            and abs(point.close - point.dividend) > DIVIDEND_EQUALITY_TOLERANCE
        ]
        if not genuine:
            continue
        first_dividend = genuine[0]
        for point in dividends:
            amount = point.dividend or 0.0
            if point.close is None:
                recorded = "no close"
            elif abs(point.close - amount) <= DIVIDEND_EQUALITY_TOLERANCE:
                recorded = f"close {point.close:g}"
            else:
                continue
            issues.append(
                QualityIssue(
                    code="dividend_as_price",
                    severity="warning",
                    message=(
                        f"{entity_id} has a price observation on "
                        f"{point.day.isoformat()} with {recorded} and "
                        f"divCash {amount:g}; a genuine dividend was "
                        f"recorded on {first_dividend.day.isoformat()}"
                    ),
                    observation_id=point.observation.id,
                    source=source,
                    entity_id=entity_id,
                )
            )
    return issues


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _outlier_issues(observations: Iterable[Observation]) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    for (source, entity_id), points in _price_groups(observations).items():
        closes = [point for point in points if point.close is not None and point.close > 0.0]
        values = [float(point.close) for point in closes if point.close is not None]
        if len(closes) <= OUTLIER_MIN_SAMPLE:
            if len(closes) >= 2:
                issues.append(
                    QualityIssue(
                        code="insufficient_sample",
                        severity="warning",
                        message=(
                            f"{entity_id} has {len(closes)} price observations, "
                            f"fewer than the {OUTLIER_MIN_SAMPLE + 1} needed for "
                            f"the outlier window"
                        ),
                        observation_id=closes[0].observation.id,
                        source=source,
                        entity_id=entity_id,
                    )
                )
            continue

        dispersion_reported = False
        for index, point in enumerate(closes):
            window = values[max(0, index - OUTLIER_WINDOW) : index]
            value = values[index]
            if len(window) < OUTLIER_MIN_SAMPLE:
                continue
            centre = _median(window)
            deviation = _median([abs(item - centre) for item in window])
            scale = MAD_SCALE * deviation
            if scale <= 0.0:
                if not dispersion_reported:
                    issues.append(
                        QualityIssue(
                            code="insufficient_sample",
                            severity="warning",
                            message=(
                                f"{entity_id} trailing window has zero dispersion; "
                                f"no outlier bound can be estimated"
                            ),
                            observation_id=point.observation.id,
                            source=source,
                            entity_id=entity_id,
                        )
                    )
                    dispersion_reported = True
                continue
            z_score = abs(value - centre) / scale
            if z_score > OUTLIER_MAD_THRESHOLD:
                lower = centre - OUTLIER_MAD_THRESHOLD * scale
                upper = centre + OUTLIER_MAD_THRESHOLD * scale
                issues.append(
                    QualityIssue(
                        code="outlier_price",
                        severity="warning",
                        message=(
                            f"{entity_id} close {value:g} on "
                            f"{point.day.isoformat()} is {z_score:.2f} robust "
                            f"standard deviations from the trailing median; "
                            f"bound [{lower:.6g}, {upper:.6g}]"
                        ),
                        observation_id=point.observation.id,
                        source=source,
                        entity_id=entity_id,
                    )
                )
    return issues
