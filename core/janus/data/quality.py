from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from ..memory.models import Observation, ObservationKind

#: How far ``published_at`` may sit after ``observed_at`` before the pair is
#: reported as clock skew. Between plausible publisher clock drift and our own
#: ingest latency; move this constant rather than a literal at the call site.
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)


def _is_naive(value: Optional[datetime]) -> bool:
    return value is not None and (
        value.tzinfo is None or value.tzinfo.utcoffset(value) is None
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

        if observation.published_at is None:
            clock_issues.append(
                QualityIssue(
                    code="missing_published_at",
                    severity="error",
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
            clock_issues.append(
                QualityIssue(
                    code="tz_naive_timestamp",
                    severity="error",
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
            clock_issues.append(
                QualityIssue(
                    code="tz_naive_timestamp",
                    severity="error",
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

        if (
            as_of is not None
            and not published_naive
            and observation.published_at is not None
            and observation.published_at > as_of
        ):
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
            if (
                not published_naive
                and observation.published_at is not None
                and (previous is None or observation.published_at > previous)
            ):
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

    return QualityReport(checked=len(observations), issues=tuple(issues))
