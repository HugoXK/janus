from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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

#: Severity of every check code, in one place: the checks below read their
#: severity from here, no caller re-declares it, and ``docs/INGESTION.md`` is
#: kept in step with this mapping by ``tests/test_quality.py``.
CHECK_SEVERITIES = {
    "duplicate_id": "error",
    "missing_provenance": "error",
    "missing_published_at": "error",
    "tz_naive_timestamp": "error",
    "published_after_ingest": "warning",
    "future_timestamp": "error",
    "missing_price": "warning",
    "non_positive_price": "error",
    "stale_feed": "warning",
    "missing_session": "error",
}


def _session_date(value: date) -> date:
    """Drop any time component, so a ``datetime`` argument is accepted too."""

    return date(value.year, value.month, value.day)


def _utc_date(value: datetime) -> date:
    """The UTC date of an instant, independent of the caller's offset."""

    return value.astimezone(timezone.utc).date()


def _is_naive(value: Optional[datetime]) -> bool:
    return value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None)

def _order_key(observation: Observation) -> tuple[object, ...]:
    """A total order over rows, safe for naive and missing timestamps.

    ``published_at`` is required by the model but a hand-written row can carry a
    naive value, and comparing an aware value with a naive one raises. The flag
    keeps those groups apart while the ISO text makes each group deterministic;
    the remaining fields are the identity the report already uses.
    """

    stamp = observation.published_at
    if stamp is None:
        return (0, "", observation.id, observation.source, observation.entity_id)
    if _is_naive(stamp):
        return (1, stamp.isoformat(), observation.id, observation.source, observation.entity_id)
    return (
        2,
        stamp.astimezone(timezone.utc).isoformat(),
        observation.id,
        observation.source,
        observation.entity_id,
    )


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


class BriefBlocked(RuntimeError):
    """Raised when a P0 source produced an error before the brief may publish."""

    def __init__(self, issues: tuple[QualityIssue, ...]) -> None:
        self.issues = issues
        lines = [
            f"- {issue.source} {issue.entity_id} {issue.code}: {issue.message}"
            for issue in issues
        ]
        super().__init__(
            f"brief blocked by {len(issues)} P0 source error(s):\n"
            + "\n".join(lines)
        )


def blocking_errors(
    report: QualityReport, *, p0_sources: set[str]
) -> tuple[QualityIssue, ...]:
    """Return the errors that must withhold the daily brief.

    Only ``severity == "error"`` from a source in ``p0_sources`` blocks;
    warnings and errors from other sources do not. The result is ordered by
    ``(source, entity_id, code)`` and equal-key ties keep the report's order, so
    the rendered message is stable for a given report. This is a pure function:
    no I/O, no network, no writes.
    """

    sources = set(p0_sources)
    return tuple(
        sorted(
            (
                issue
                for issue in report.errors
                if issue.source in sources
            ),
            key=lambda issue: (issue.source, issue.entity_id, issue.code),
        )
    )


def assert_brief_allowed(
    report: QualityReport, *, p0_sources: set[str]
) -> None:
    """Raise ``BriefBlocked`` if a P0 source produced an error."""

    issues = blocking_errors(report, p0_sources=p0_sources)
    if issues:
        raise BriefBlocked(issues)


def check_observations(
    observations: list[Observation],
    *,
    as_of: Optional[datetime] = None,
    max_age_days: int = 7,
    expected_sessions: Optional[Iterable[date]] = None,
) -> QualityReport:
    """Fail closed on provenance and price errors; warn on stale feeds.

    ``expected_sessions`` are the session dates the caller expects a price for —
    the trading calendar is the caller's input, not this module's. An entity
    with no price observation on one of those dates is a ``missing_session``
    error; dates after ``as_of`` are not judged, and repeating a date does not
    repeat the issue. The session cut is the UTC date of ``as_of``; sessions are
    compared on the UTC date of ``published_at``. The split, dividend and outlier
    families are bounded by the same ``as_of``: a row after it, or one whose
    clock is missing or naive, is left to the clock family instead of being
    judged at a date the caller cannot trust.
    """

    issues: list[QualityIssue] = []
    seen: set[str] = set()
    latest_prices: dict[str, Observation] = {}
    priced_dates: dict[str, set[date]] = {}

    # One canonical iteration order: duplicate-id attribution, tie-breaks and
    # the report must be a function of the row multiset, not of caller order.
    for observation in sorted(observations, key=_order_key):
        published_naive = _is_naive(observation.published_at)

        if observation.id in seen:
            issues.append(
                QualityIssue(
                    code="duplicate_id",
                    severity=CHECK_SEVERITIES["duplicate_id"],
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
                    severity=CHECK_SEVERITIES["missing_provenance"],
                    message="source or raw_hash is missing",
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )

        if observation.published_at is None:
            issues.append(
                QualityIssue(
                    code="missing_published_at",
                    severity=CHECK_SEVERITIES["missing_published_at"],
                    message=(
                        "published_at is missing, so publication order, the "
                        "as-of boundary and freshness cannot be trusted"
                    ),
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )
        if published_naive:
            issues.append(
                QualityIssue(
                    code="tz_naive_timestamp",
                    severity=CHECK_SEVERITIES["tz_naive_timestamp"],
                    message=(
                        "published_at is timezone-naive, so its as-of boundary cannot be trusted"
                    ),
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )
        elif _is_naive(observation.observed_at):
            issues.append(
                QualityIssue(
                    code="tz_naive_timestamp",
                    severity=CHECK_SEVERITIES["tz_naive_timestamp"],
                    message=(
                        "observed_at is timezone-naive, so the ingest clock cannot be trusted"
                    ),
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )
        elif (
            observation.observed_at is not None
            and observation.published_at is not None
        ):
            skew = observation.published_at - observation.observed_at
            if skew > CLOCK_SKEW_TOLERANCE:
                issues.append(
                    QualityIssue(
                        code="published_after_ingest",
                        severity=CHECK_SEVERITIES["published_after_ingest"],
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

        if (
            as_of is not None
            and not published_naive
            and observation.published_at is not None
            and observation.published_at > as_of
        ):
            issues.append(
                QualityIssue(
                    code="future_timestamp",
                    severity=CHECK_SEVERITIES["future_timestamp"],
                    message="published_at is after the as-of time",
                    observation_id=observation.id,
                    source=observation.source,
                    entity_id=observation.entity_id,
                )
            )

        if observation.kind is ObservationKind.price:
            stamp = observation.published_at
            previous = latest_prices.get(observation.entity_id)
            # Tie-break equal stamps on the row identity: "latest" must not
            # depend on the order the caller handed us the observations in.
            if not published_naive and stamp is not None and (
                previous is None
                or (stamp, observation.id, observation.source, observation.entity_id)
                > (
                    previous.published_at,
                    previous.id,
                    previous.source,
                    previous.entity_id,
                )
            ):
                latest_prices[observation.entity_id] = observation
            if not published_naive and stamp is not None:
                priced_dates.setdefault(observation.entity_id, set()).add(
                    _utc_date(stamp)
                )
            close = observation.value.get("close")
            if close is None:
                issues.append(
                    QualityIssue(
                        code="missing_price",
                        severity=CHECK_SEVERITIES["missing_price"],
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
                        severity=CHECK_SEVERITIES["missing_price"],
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
                        severity=CHECK_SEVERITIES["non_positive_price"],
                        message=f"close is not positive: {value}",
                        observation_id=observation.id,
                        source=observation.source,
                        entity_id=observation.entity_id,
                    )
                )

    if as_of is not None:
        cutoff = as_of - timedelta(days=max_age_days)
        for entity_id, latest in latest_prices.items():
            if latest.published_at < cutoff:
                age = as_of - latest.published_at
                issues.append(
                    QualityIssue(
                        code="stale_feed",
                        severity=CHECK_SEVERITIES["stale_feed"],
                        message=(
                            f"latest price for {entity_id} from {latest.source} "
                            f"is older than {max_age_days} days "
                            f"(published {latest.published_at.isoformat()}, "
                            f"age {age})"
                        ),
                        observation_id=latest.id,
                        source=latest.source,
                        entity_id=entity_id,
                    )
                )

    if expected_sessions is not None:
        sessions = sorted({_session_date(day) for day in expected_sessions})
        if as_of is not None:
            cutoff_date = _utc_date(as_of)
            sessions = [day for day in sessions if day <= cutoff_date]
        for entity_id, covered in priced_dates.items():
            for day in sessions:
                if day in covered:
                    continue
                issues.append(
                    QualityIssue(
                        code="missing_session",
                        severity=CHECK_SEVERITIES["missing_session"],
                        message=(
                            f"no price observation for {entity_id} from "
                            f"{latest_prices[entity_id].source} "
                            f"on {day.isoformat()}"
                        ),
                        # A gap has no single observation to point at; the
                        # entity id is the identity the caller can act on.
                        observation_id=entity_id,
                        source=latest_prices[entity_id].source,
                        entity_id=entity_id,
                    )
                )

    # The price families are extra inputs to the same report, so they land in
    # the same single order rather than in a parallel block: one sort over every
    # code keeps the report byte-stable across input orderings.
    issues.extend(
        [
            *_split_issues(observations, as_of=as_of),
            *_dividend_issues(observations, as_of=as_of),
            *_outlier_issues(observations, as_of=as_of),
        ]
    )

    # One order for every code, not just the clock family: the same observations
    # in any input order render identically, which is what the daily brief and
    # the P0 gate will compare against.
    issues.sort(
        key=lambda issue: (
            issue.source,
            issue.entity_id,
            issue.code,
            issue.observation_id,
        )
    )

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


def _in_as_of(stamp: Optional[datetime], as_of: Optional[datetime]) -> bool:
    """Whether a price row's clock is known and inside the as-of boundary.

    A missing or naive ``published_at`` is already a clock-family error, so the
    price families skip the row instead of guessing a date for it; judging it
    would silently attribute a split or an outlier to a date nobody can trust.
    """

    if stamp is None or _is_naive(stamp):
        return False
    return as_of is None or stamp <= as_of


def _price_groups(
    observations: Iterable[Observation],
    *,
    as_of: Optional[datetime],
) -> dict[tuple[str, str], list[_PricePoint]]:
    groups: dict[tuple[str, str], list[_PricePoint]] = {}
    for observation in observations:
        if observation.kind is not ObservationKind.price:
            continue
        if not _in_as_of(observation.published_at, as_of):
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


def _split_issues(
    observations: Iterable[Observation], *, as_of: Optional[datetime]
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    for (source, entity_id), points in _price_groups(observations, as_of=as_of).items():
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


def _dividend_issues(
    observations: Iterable[Observation], *, as_of: Optional[datetime]
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    for (source, entity_id), points in _price_groups(observations, as_of=as_of).items():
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


def _outlier_issues(
    observations: Iterable[Observation], *, as_of: Optional[datetime]
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    for (source, entity_id), points in _price_groups(observations, as_of=as_of).items():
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
