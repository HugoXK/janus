from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

from ..memory.models import Observation, ObservationKind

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
    return value is not None and (
        value.tzinfo is None or value.tzinfo.utcoffset(value) is None
    )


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
    compared on the UTC date of ``published_at``.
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
                        "published_at is timezone-naive, so its as-of boundary "
                        "cannot be trusted"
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
                        "observed_at is timezone-naive, so the ingest clock "
                        "cannot be trusted"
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
