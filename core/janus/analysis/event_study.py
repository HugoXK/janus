"""Event study: abnormal returns and CAR around explicit event windows (#131).

An event study asks one narrow question: once an event is on the tape, how far
did the entity's return move from what its own pre-event history says is normal?
The answer is only honest if the normal-return model never sees the event, so
the estimation window ends before the event window starts and the event window is
read forward only. Both windows are session offsets from the event date, and a
window that is not fully observable at ``as_of`` excludes the event instead of
shortening it.

Normal return is the mean daily return over the estimation window: a mean
adjustment, not a market model. That keeps the card free of a regression
dependency and makes the arithmetic checkable by hand.

Nothing here is a forecast and nothing here trades. The report says what it is:
a historical measurement over a fixed window with a citation per event.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Optional, Sequence

from ..memory.models import Observation, ObservationKind
from ..memory.store import JanusStore
from .bars import require_daily_bar
from .event_templates import EVENT_TYPES, TemplateInsufficient

#: A mean needs a little history to mean anything. Ten sessions is the floor the
#: card states, and it is small enough that a young listing still gets an answer.
MIN_ESTIMATION_POINTS = 10

#: Reported floats are rounded to this many decimals. Twelve keeps the
#: per-event arithmetic reproducible to the card's 1e-12 tolerance while hiding
#: binary float noise from byte comparisons.
VALUE_DECIMALS = 12


class EventStudyInputError(ValueError):
    """Invalid caller input (CLI exit 2)."""


class EventStudyDataError(ValueError):
    """Unusable data for a study that was otherwise well-formed (CLI exit 3)."""


class EventStudyInsufficientError(TemplateInsufficient):
    """Not enough events (or estimation history) for the requested study."""


@dataclass(frozen=True)
class EventStudySpec:
    """What to study: event types, two session windows, and a size floor.

    ``estimation_window`` and ``event_window`` are inclusive ``(start, end)``
    offsets in sessions relative to the event date. The estimation window must
    end before the event window starts — that is the look-ahead guard, expressed
    in the type the caller passes rather than in a comment, and it keeps the
    normal-return mean from ever containing an event-window session.
    """

    event_types: tuple[str, ...]
    estimation_window: tuple[int, int] = (-60, -10)
    event_window: tuple[int, int] = (-5, 5)
    min_events: int = 5

    def __post_init__(self) -> None:
        types = tuple(str(item).strip() for item in self.event_types)
        if not types:
            raise EventStudyInputError("event_types must name at least one event type")
        for event_type in types:
            if event_type not in EVENT_TYPES:
                raise EventStudyInputError(
                    f"unknown event_type {event_type!r}; expected one of "
                    + ", ".join(EVENT_TYPES)
                )
        estimation = _window(self.estimation_window, "estimation window")
        if estimation[0] > estimation[1]:
            raise EventStudyInputError(
                "estimation window must be (start, end) with start <= end, "
                f"got {tuple(self.estimation_window)!r}"
            )
        if estimation[1] >= 0:
            raise EventStudyInputError("estimation window must end before the event")
        event = _window(self.event_window, "event window")
        if event[0] >= event[1]:
            raise EventStudyInputError(
                "event window must be (start, end) with start < end, "
                f"got {tuple(self.event_window)!r}"
            )
        if estimation[1] >= event[0]:
            raise EventStudyInputError(
                "estimation window must end before the event window starts "
                f"(estimation ends at offset {estimation[1]}, "
                f"event window starts at {event[0]})"
            )
        if self.min_events < 1:
            raise EventStudyInputError("min_events must be at least 1")
        object.__setattr__(self, "event_types", tuple(dict.fromkeys(types)))
        object.__setattr__(self, "estimation_window", estimation)
        object.__setattr__(self, "event_window", event)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_types": list(self.event_types),
            "estimation_window": list(self.estimation_window),
            "event_window": list(self.event_window),
            "min_events": self.min_events,
            "min_estimation_points": MIN_ESTIMATION_POINTS,
        }


def _window(value: Any, label: str) -> tuple[int, int]:
    try:
        start, end = value
    except (TypeError, ValueError) as exc:
        raise EventStudyInputError(f"{label} must be a (start, end) pair") from exc
    for item in (start, end):
        if isinstance(item, bool) or not isinstance(item, int):
            raise EventStudyInputError(f"{label} offsets must be integers, got {value!r}")
    return int(start), int(end)


@dataclass(frozen=True)
class EventResult:
    """One event's abnormal returns, its CAR, and the observations proving it."""

    event_id: str
    entity_id: str
    event_type: str
    event_date: date
    ar: tuple[float, ...]
    car: float
    citations: tuple[str, ...]
    normal_return: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "entity_id": self.entity_id,
            "event_type": self.event_type,
            "event_date": self.event_date.isoformat(),
            "ar": [_round(value) for value in self.ar],
            "car": _round(self.car),
            "normal_return": _round(self.normal_return),
            "citations": list(self.citations),
        }


@dataclass(frozen=True)
class EventStudyReport:
    """The study's rows plus every event it refused to score, named and counted."""

    as_of: datetime
    spec: EventStudySpec
    events: tuple[EventResult, ...]
    skipped_no_citation: tuple[str, ...] = ()
    skipped_incomplete_window: tuple[str, ...] = ()
    skipped_no_session: tuple[str, ...] = ()

    @property
    def n_events(self) -> int:
        return len(self.events)

    @property
    def mean_car(self) -> Optional[float]:
        if not self.events:
            return None
        return math.fsum(event.car for event in self.events) / len(self.events)

    @property
    def median_car(self) -> Optional[float]:
        if not self.events:
            return None
        return statistics.median(event.car for event in self.events)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.astimezone(timezone.utc).isoformat(),
            "spec": self.spec.to_dict(),
            "events": [event.to_dict() for event in self.events],
            "mean_car": None if self.mean_car is None else _round(self.mean_car),
            "median_car": None if self.median_car is None else _round(self.median_car),
            "n_events": self.n_events,
            "skipped_no_citation": list(self.skipped_no_citation),
            "skipped_incomplete_window": list(self.skipped_incomplete_window),
            "skipped_no_session": list(self.skipped_no_session),
        }

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def report_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _round(value: float) -> float:
    return round(float(value), VALUE_DECIMALS)


def _require_aware(value: Any, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise EventStudyInputError(f"{label} must be a datetime")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _finite_number(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def _session_date(observation: Observation) -> date:
    """A price row's own session: ``value["date"]`` when present, else the stamp.

    Sources that publish a bar at the session close carry the trading date in the
    payload; the demo and the brief reader only stamp ``published_at``. Reading
    both here keeps one session definition instead of two.
    """

    raw = observation.value.get("date")
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    return observation.published_at.astimezone(timezone.utc).date()


def _session_returns(
    store: JanusStore, entity_id: str, as_of: datetime
) -> tuple[list[date], list[Optional[float]]]:
    """Ordered sessions and simple daily returns; the last row per session wins.

    A duplicate session is resolved by ``(published_at, observation id)`` so the
    answer does not depend on query order, and a non-positive close drops the
    session rather than producing an infinite return.
    """

    latest: dict[date, tuple[datetime, str, float]] = {}
    for observation in store.query_observations_as_of(entity_id, as_of, ObservationKind.price):
        try:
            require_daily_bar(
                observation.value, entity_id=entity_id, source=observation.source
            )
        except ValueError as exc:
            raise EventStudyDataError(str(exc)) from exc
        close = _finite_number(observation.value.get("close"))
        if close is None or close <= 0.0:
            continue
        session = _session_date(observation)
        previous = latest.get(session)
        if previous is None or (observation.published_at, observation.id) > (
            previous[0],
            previous[1],
        ):
            latest[session] = (observation.published_at, observation.id, close)
    sessions = sorted(latest)
    returns: list[Optional[float]] = [None]
    for index in range(1, len(sessions)):
        previous_close = latest[sessions[index - 1]][2]
        returns.append(latest[sessions[index]][2] / previous_close - 1.0)
    return sessions, returns


def _event_date(observation: Observation) -> date:
    raw = observation.value.get("event_date")
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc).date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw).date()
        except ValueError:
            try:
                return date.fromisoformat(raw)
            except ValueError:
                pass
    return observation.published_at.astimezone(timezone.utc).date()


def _citations(
    store: JanusStore, observation: Observation, as_of: datetime
) -> tuple[str, ...]:
    """Citation ids that resolve to an observation visible at ``as_of``.

    An event row may name the observations that prove it under ``citation_ids``.
    When it does, every one of them must still be resolvable at the clock —
    otherwise the event is skipped and counted, never scored on an invisible
    citation. Without that key the event's own observation is the proof.
    """

    raw = observation.value.get("citation_ids")
    if raw is None:
        return (observation.id,)
    if not isinstance(raw, (list, tuple)):
        raise EventStudyInputError(
            f"event {observation.id}: citation_ids must be a list of observation ids"
        )
    resolved: list[str] = []
    missing: list[str] = []
    for item in raw:
        candidate = str(item).strip()
        if not candidate:
            raise EventStudyInputError(
                f"event {observation.id}: citation_ids cannot contain an empty id"
            )
        found = store.get_observation(candidate)
        if found is None or found.published_at > as_of:
            missing.append(candidate)
            continue
        resolved.append(candidate)
    if missing:
        # The citation list is the event's proof, and a subset is not proof: an
        # event naming even one invisible id is skipped and counted by the caller.
        return ()
    return tuple(sorted(set(resolved)))


def _entities(store: JanusStore, entity_ids: Optional[Sequence[str]]) -> list[str]:
    if entity_ids is not None:
        return sorted({str(item) for item in entity_ids})
    rows = store.connection.execute(
        "SELECT DISTINCT entity_id FROM observation ORDER BY entity_id"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _event_observations(
    store: JanusStore,
    entity_id: str,
    as_of: datetime,
    spec: EventStudySpec,
) -> list[Observation]:
    wanted = set(spec.event_types)
    found: list[Observation] = []
    for observation in store.query_observations_as_of(entity_id, as_of):
        event_type = observation.value.get("event_type")
        if not isinstance(event_type, str) or event_type.strip() not in wanted:
            continue
        if _event_date(observation) > as_of.date():
            # The event has not happened at the clock; it is invisible, not
            # skipped, so it does not inflate any skip counter either.
            continue
        found.append(observation)
    return found


def _insufficient(entity_id: str, available: int) -> EventStudyInsufficientError:
    return EventStudyInsufficientError(
        f"insufficient estimation history for {entity_id}: {available} return(s) "
        f"< {MIN_ESTIMATION_POINTS} required",
        n=available,
        min_n=MIN_ESTIMATION_POINTS,
    )


def run_event_study(
    store: JanusStore,
    *,
    spec: EventStudySpec,
    as_of: datetime,
    entity_ids: Optional[Sequence[str]] = None,
) -> EventStudyReport:
    """Score every event visible at ``as_of`` with a mean-adjusted normal return.

    Events published after ``as_of`` never enter (the store query enforces the
    clock) and events whose event window is not fully observable at ``as_of`` are
    excluded and counted. The mean/median CAR is over scored events only.
    """

    stamp = _require_aware(as_of, "as_of")
    if not isinstance(spec, EventStudySpec):
        raise EventStudyInputError("spec must be an EventStudySpec")

    results: list[EventResult] = []
    skipped_no_citation: list[str] = []
    skipped_incomplete: list[str] = []
    skipped_no_session: list[str] = []

    for entity_id in _entities(store, entity_ids):
        sessions, returns = _session_returns(store, entity_id, stamp)
        position_of = {session: index for index, session in enumerate(sessions)}
        events = _event_observations(store, entity_id, stamp, spec)
        if not events:
            continue
        for observation in events:
            label = f"{entity_id}:{observation.id}"
            citations = _citations(store, observation, stamp)
            if not citations:
                skipped_no_citation.append(label)
                continue
            position = position_of.get(_event_date(observation))
            if position is None:
                skipped_no_session.append(label)
                continue
            estimation = [
                position + offset
                for offset in range(spec.estimation_window[0], spec.estimation_window[1] + 1)
            ]
            usable = [index for index in estimation if 0 < index < len(returns)]
            if len(usable) < MIN_ESTIMATION_POINTS:
                raise _insufficient(entity_id, len(usable))
            sample = [returns[index] for index in usable]
            if any(value is None for value in sample):
                raise _insufficient(entity_id, sum(value is not None for value in sample))
            normal = math.fsum(value for value in sample if value is not None) / len(sample)

            window = [
                position + offset
                for offset in range(spec.event_window[0], spec.event_window[1] + 1)
            ]
            if min(window) < 1 or max(window) >= len(returns):
                skipped_incomplete.append(label)
                continue
            abnormal = [returns[index] for index in window]
            if any(value is None for value in abnormal):
                skipped_incomplete.append(label)
                continue
            ar = tuple(float(value) - normal for value in abnormal if value is not None)
            results.append(
                EventResult(
                    event_id=observation.id,
                    entity_id=entity_id,
                    event_type=str(observation.value["event_type"]).strip(),
                    event_date=_event_date(observation),
                    ar=ar,
                    car=math.fsum(ar),
                    citations=citations,
                    normal_return=normal,
                )
            )

    results.sort(key=lambda item: (item.event_date, item.entity_id, item.event_id))
    report = EventStudyReport(
        as_of=stamp,
        spec=spec,
        events=tuple(results),
        skipped_no_citation=tuple(sorted(skipped_no_citation)),
        skipped_incomplete_window=tuple(sorted(skipped_incomplete)),
        skipped_no_session=tuple(sorted(skipped_no_session)),
    )
    if report.n_events < spec.min_events:
        raise EventStudyInsufficientError(
            f"insufficient events: {report.n_events} scored < min_events {spec.min_events}",
            n=report.n_events,
            min_n=spec.min_events,
        )
    return report
