"""Read-only source health scoring and poll backoff.

Runs are the rows ``data.scheduler`` already writes to ``ingestion_run``; this
module turns them into a reviewable score and a deterministic interval. It does
not poll, schedule, or write, and it never fabricates a score for a source with
no completed runs.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from ..memory.store import JanusStore

FLOOR_SECONDS = 300
CEILING_SECONDS = 86_400
RECENCY_HORIZON_HOURS = 72.0
HEALTHY_SCORE = 80.0
DEGRADED_SCORE = 50.0

INSUFFICIENT_STATUS = "insufficient data"

#: Freshness target in hours per shipped source. A source that appends a daily
#: bar can be a day behind without being broken; a news feed cannot. These are
#: data SLOs, separate from the 0..100 health score: the score says how well the
#: source has been behaving, the SLO says whether the last good row is current.
FRESHNESS_SLO_HOURS: dict[str, float] = {
    "gdelt": 24.0,
    "rss": 24.0,
    "tiingo": 72.0,
    "yfinance": 72.0,
    "fred": 72.0,
    "sec_edgar": 72.0,
}
DEFAULT_FRESHNESS_SLO_HOURS = 72.0


class SourceHealthError(ValueError):
    """Invalid input the caller must fix (CLI exit 2)."""


@dataclass(frozen=True)
class SourceRun:
    source: str
    started_at: datetime
    finished_at: Optional[datetime]
    status: str
    fetched: int
    failed: int


@dataclass(frozen=True)
class SourceHealth:
    source: str
    status: str
    score: Optional[float]
    last_success_age_hours: Optional[float]
    failure_count: int
    error_rate: Optional[float]
    recency: Optional[float]
    reliability: Optional[float]
    availability: Optional[float]
    # True when at least one completed run of this source fetched nothing. Such
    # a run proves the feed answered, not that it carried anything, so it never
    # counts as a success; the flag keeps that judgement visible in the record
    # instead of hiding it in the score.
    empty_feed: bool = False

    @property
    def scored(self) -> bool:
        return self.score is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "score": self.score,
            "last_success_age_hours": self.last_success_age_hours,
            "failure_count": self.failure_count,
            "error_rate": self.error_rate,
            "recency": self.recency,
            "reliability": self.reliability,
            "availability": self.availability,
            "empty_feed": self.empty_feed,
        }


@dataclass(frozen=True)
class LoadedRuns:
    runs: Mapping[str, list[SourceRun]]
    sources: tuple[str, ...]
    invalid: frozenset[str]


def _aware(stamp: datetime, label: str) -> None:
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise SourceHealthError(f"invalid input — {label} must be timezone-aware")


def _parse_stamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise SourceHealthError(f"invalid input — {label} is missing")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SourceHealthError(f"invalid input — {label} is not ISO") from exc
    _aware(stamp, label)
    return stamp.astimezone(timezone.utc)


def _count(payload: Mapping[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SourceHealthError(f"invalid input — counts.{key} is not a count")
    return value


def run_from_row(row: Mapping[str, Any]) -> Optional[SourceRun]:
    """Parse one ``ingestion_run`` row, or ``None`` when it is unusable."""

    try:
        source = str(row["source"])
        started_at = _parse_stamp(row["started_at"], "started_at")
        finished_at = (
            None if row["finished_at"] is None else _parse_stamp(row["finished_at"], "finished_at")
        )
        status = str(row["status"])
        counts = json.loads(row["counts"])
        if not isinstance(counts, Mapping):
            return None
        fetched = _count(counts, "fetched")
        failed = _count(counts, "failed")
    except (KeyError, TypeError, ValueError, SourceHealthError):
        return None
    return SourceRun(
        source=source,
        started_at=started_at,
        finished_at=finished_at,
        status=status,
        fetched=fetched,
        failed=failed,
    )


def load_runs(store: JanusStore, *, as_of: datetime) -> LoadedRuns:
    """Read the runs finished at or before ``as_of`` plus every known source.

    A run is countable at the clock only when ``finished_at`` is set and no later
    than ``as_of``: a run that started before the clock but finished after it was
    still in flight, so its counts are facts that did not exist at ``as_of``.
    Those rows are skipped exactly like ``status == "running"`` ones, and the
    source still shows up (as ``insufficient data`` when nothing else completed).
    """

    _aware(as_of, "as_of")
    clock = as_of.astimezone(timezone.utc)
    stamp = clock.isoformat()
    rows = store.connection.execute(
        """
        SELECT source, started_at, finished_at, status, counts
        FROM ingestion_run
        WHERE started_at <= ?
        ORDER BY source ASC, started_at ASC, id ASC
        """,
        (stamp,),
    ).fetchall()
    observed = store.connection.execute(
        "SELECT DISTINCT source FROM observation WHERE published_at <= ?",
        (stamp,),
    ).fetchall()

    grouped: dict[str, list[SourceRun]] = {}
    invalid: set[str] = set()
    sources = {str(row["source"]) for row in observed}
    for row in rows:
        source = str(row["source"])
        sources.add(source)
        run = run_from_row(row)
        if run is None:
            invalid.add(source)
            continue
        if run.status == "running" or run.finished_at is None or run.finished_at > clock:
            continue
        grouped.setdefault(source, []).append(run)
    return LoadedRuns(
        runs={source: grouped.get(source, []) for source in sources},
        sources=tuple(sorted(sources)),
        invalid=frozenset(invalid),
    )


def insufficient_health(source: str, *, empty_feed: bool = False) -> SourceHealth:
    """The explicit no-record state; never a 100 or a 0."""

    return SourceHealth(
        source=source,
        status=INSUFFICIENT_STATUS,
        score=None,
        last_success_age_hours=None,
        failure_count=0,
        error_rate=None,
        recency=None,
        reliability=None,
        availability=None,
        empty_feed=empty_feed,
    )


def health_score(
    runs: Iterable[SourceRun],
    *,
    as_of: datetime,
    source: Optional[str] = None,
) -> SourceHealth:
    """Score a source in ``0..100`` from recency, error rate, and run failures.

    ``score = 100 * (0.5 * recency + 0.3 * reliability + 0.2 * availability)``
    where ``recency`` decays linearly to zero over 72 hours since the last
    successful run, ``reliability = 1 - failed/fetched``, and ``availability =
    1 - failed_runs/total_runs``. Components are returned so a score is never an
    opaque number. No completed run means ``insufficient data``, not a score.
    """

    _aware(as_of, "as_of")
    clock = as_of.astimezone(timezone.utc)
    records = [run for run in runs if run.started_at <= clock]
    names = {run.source for run in records}
    if source is not None:
        names.add(source)
    if len(names) > 1:
        raise SourceHealthError("invalid input — mixed sources: " + ", ".join(sorted(names)))
    name = source or (records[0].source if records else "")
    if not records:
        return insufficient_health(name)

    for run in records:
        if run.finished_at is not None:
            _aware(run.finished_at, f"{run.source} finished_at")
    # A completed run that fetched nothing is not a success: it proves the feed
    # answered, not that it carried a row. Counted as one, an empty run reset
    # ``last_success_age`` and scored a source that delivered nothing at 99.3 or
    # 100, so an empty run landing now could repair an otherwise-degraded source.
    empty_runs = [
        run
        for run in records
        if run.status == "completed"
        and run.failed == 0
        and run.fetched == 0
        and run.finished_at is not None
    ]
    successes = [
        run.finished_at
        for run in records
        if run.status == "completed"
        and run.failed == 0
        and run.fetched > 0
        and run.finished_at is not None
    ]
    empty_feed = bool(empty_runs)
    # Nothing but empty runs: there is no evidence to score, so the explicit
    # insufficient state stays reachable instead of a fabricated middle score.
    if not successes and empty_feed and all(
        run.status == "completed" and run.failed == 0 for run in records
    ):
        return insufficient_health(name, empty_feed=True)
    last_success = max(successes) if successes else None
    if last_success is not None and last_success > clock:
        raise SourceHealthError(
            f"invalid input — negative age for {name}: latest "
            f"{last_success.isoformat()} is after as_of {clock.isoformat()}"
        )
    age_hours = None if last_success is None else (clock - last_success).total_seconds() / 3600.0
    recency = 0.0 if age_hours is None else max(0.0, 1.0 - age_hours / RECENCY_HORIZON_HOURS)

    fetched = sum(run.fetched for run in records)
    failed = sum(run.failed for run in records)
    error_rate = failed / fetched if fetched else 0.0
    failed_runs = sum(1 for run in records if run.status != "completed" or run.failed > 0)
    availability = 1.0 - failed_runs / len(records)
    reliability = 1.0 - error_rate

    for label, value in (
        ("recency", recency),
        ("reliability", reliability),
        ("availability", availability),
    ):
        if not math.isfinite(value):
            raise SourceHealthError(f"invalid input — {label} is not finite")
    score = 100.0 * (0.5 * recency + 0.3 * reliability + 0.2 * availability)
    if score >= HEALTHY_SCORE:
        status = "healthy"
    elif score >= DEGRADED_SCORE:
        status = "degraded"
    else:
        status = "failing"
    return SourceHealth(
        source=name,
        status=status,
        score=score,
        last_success_age_hours=age_hours,
        failure_count=failed_runs,
        error_rate=error_rate,
        recency=recency,
        reliability=reliability,
        availability=availability,
        empty_feed=empty_feed,
    )


def consecutive_failures(runs: Iterable[SourceRun], *, as_of: datetime) -> Optional[int]:
    """Length of the trailing failure streak among the countable runs at ``as_of``.

    A run counts exactly when ``load_runs`` would count it: it has started and
    finished no later than ``as_of`` and is not ``running``. A success is the
    score's success rule — ``completed`` with zero failures and at least one
    fetched row; every other countable run (``partial``, ``failed``, ``refused``,
    or an empty ``completed`` run) is a failure. Returns ``None`` when there is
    no countable run, never ``0``: an unseen source has no streak to back off.
    """

    _aware(as_of, "as_of")
    clock = as_of.astimezone(timezone.utc)
    streak = 0
    seen = False
    for run in runs:
        if run.status == "running" or run.finished_at is None or run.started_at > clock:
            continue
        _aware(run.finished_at, f"{run.source} finished_at")
        if run.finished_at > clock:
            continue
        seen = True
        if run.status == "completed" and run.failed == 0 and run.fetched > 0:
            streak = 0
        else:
            streak += 1
    return streak if seen else None


def freshness_target_hours(source: str) -> float:
    """The documented freshness target for a source, in hours."""

    return FRESHNESS_SLO_HOURS.get(source, DEFAULT_FRESHNESS_SLO_HOURS)


def freshness_slo(
    health: SourceHealth, *, target_hours: Optional[float] = None
) -> dict[str, Any]:
    """One source's freshness SLO state.

    ``met`` and ``missed`` are decided only from a last-success age. A source
    with no completed successful run is ``insufficient``: a missing run is not a
    stale feed and must not be reported as either green or red. ``missed`` is a
    data state, not an ingestion failure; the score and this block are separate
    so an operator can tell "the job is broken" from "the feed is late".
    """

    target = freshness_target_hours(health.source) if target_hours is None else target_hours
    if not math.isfinite(target) or target <= 0:
        raise SourceHealthError("invalid input — target_hours must be positive and finite")
    age = health.last_success_age_hours
    if age is None:
        state = "insufficient"
    elif age <= target:
        state = "met"
    else:
        state = "missed"
    return {
        "source": health.source,
        "state": state,
        "target_hours": target,
        "last_success_age_hours": age,
    }


def source_freshness(
    store: JanusStore, *, as_of: datetime
) -> dict[str, Any]:
    """Read every known source and report its freshness SLO at ``as_of``.

    The store is read, never written. ``sources`` is sorted so the payload and
    its digest are stable; an aggregate state is ``degraded`` when any source
    missed, ``unknown`` when none has enough history, and ``ok`` otherwise.
    """

    loaded = load_runs(store, as_of=as_of)
    rows = []
    for source in loaded.sources:
        health = (
            insufficient_health(source)
            if source in loaded.invalid and not loaded.runs.get(source)
            else health_score(loaded.runs.get(source, []), as_of=as_of, source=source)
        )
        rows.append(freshness_slo(health))
    states = {row["state"] for row in rows}
    if not rows or states == {"insufficient"}:
        status = "unknown"
    elif "missed" in states:
        status = "degraded"
    else:
        status = "ok"
    return {
        "as_of": as_of.astimezone(timezone.utc).isoformat(),
        "status": status,
        "sources": rows,
    }


def next_poll_interval(score: float, consecutive_failures: int) -> int:
    """Seconds to wait, bounded by the floor and ceiling and monotone in failures."""

    if not math.isfinite(score) or not 0.0 <= score <= 100.0:
        raise SourceHealthError("invalid input — score must be between 0 and 100")
    if isinstance(consecutive_failures, bool) or consecutive_failures < 0:
        raise SourceHealthError("invalid input — consecutive_failures must be >= 0")
    base = FLOOR_SECONDS + (CEILING_SECONDS - FLOOR_SECONDS) * (1.0 - score / 100.0)
    exponent = min(consecutive_failures, 8)
    interval = base * (2**exponent)
    return int(min(CEILING_SECONDS, max(FLOOR_SECONDS, round(interval))))
