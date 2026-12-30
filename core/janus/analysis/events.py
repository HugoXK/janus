"""Normalized point-in-time events and their window flags.

Events arrive as tagged observations or explicit rows carrying an
``event_type``, ``entity_id``, ``published_at`` and the observation that proves
them. The slice supported here is earnings, guidance, M&A, litigation, and
insider events.

Three rules keep the surface honest:

- **Point-in-time only.** An event is visible when ``published_at <= as_of``.
  A missing or naive ``published_at`` raises :class:`EventTimeError` naming the
  field; it is never coerced to UTC.
- **Provenance or a count.** A row without a ``source_observation_id`` is
  skipped and listed in ``skipped_no_provenance``, never dropped silently.
- **Configuration owns the window.** Flag names embed the configured window
  (``event_earnings_30d``); nothing in the computation assumes a length.

``event_id`` is a SHA-256 over the normalized fields, so the same event yields
the same id regardless of row order or payload key order.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

from ..config import Settings
from ..memory.models import Observation

EVENT_TYPES: tuple[str, ...] = (
    "earnings", "guidance", "ma", "litigation", "insider"
)
EVENT_TYPE_ALIASES: dict[str, str] = {"m&a": "ma"}
DEFAULT_EVENT_WINDOWS_DAYS: dict[str, int] = {
    "earnings": 30,
    "guidance": 30,
    "ma": 30,
    "litigation": 30,
    "insider": 30,
}
CONFIG_SECTION = "analysis"
CONFIG_KEY = "event_windows"


class EventError(ValueError):
    """Base class for an event that cannot be normalized."""


class UnknownEventType(EventError):
    """The row names an event type outside the supported slice."""


class EventTimeError(EventError):
    """``published_at`` (or ``as_of``) is missing or timezone-naive."""


class MissingProvenance(EventError):
    """The row carries no ``source_observation_id``; the batch skips it."""


def _canonical_event_type(value: Any) -> str:
    text = str(value).strip().lower() if value is not None else ""
    text = EVENT_TYPE_ALIASES.get(text, text)
    if text not in EVENT_TYPES:
        raise UnknownEventType(
            f"unknown event_type {value!r}; expected one of {', '.join(EVENT_TYPES)}"
        )
    return text


def _aware_datetime(value: Any) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise EventTimeError(
                f"published_at is not an ISO-8601 timestamp: {value!r}"
            ) from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise EventTimeError(
            "published_at is required and must be a timezone-aware datetime"
        )
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        raise EventTimeError(
            "published_at must be timezone-aware; a naive value is rejected, not coerced"
        )
    return parsed.astimezone(timezone.utc)


def _require_aware(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise EventTimeError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise EventTimeError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _event_id(
    event_type: str,
    entity_id: str,
    published_at: datetime,
    source_observation_id: str,
    payload: Mapping[str, Any],
) -> str:
    body = {
        "event_type": event_type,
        "entity_id": entity_id,
        "published_at": published_at.isoformat(),
        "source_observation_id": source_observation_id,
        "payload": dict(payload),
    }
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return f"evt_{digest[:32]}"


@dataclass(frozen=True)
class EventRecord:
    """One normalized event, linked to the observation that published it."""

    event_type: str
    entity_id: str
    published_at: datetime
    source_observation_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(init=False)

    def __post_init__(self) -> None:
        event_type = _canonical_event_type(self.event_type)
        if not isinstance(self.entity_id, str) or not self.entity_id.strip():
            raise EventError("entity_id is required")
        published_at = _aware_datetime(self.published_at)
        if (
            not isinstance(self.source_observation_id, str)
            or not self.source_observation_id.strip()
        ):
            raise MissingProvenance(
                "source_observation_id is required; the event is skipped, not dropped"
            )
        if not isinstance(self.payload, Mapping):
            raise EventError("payload must be a mapping")
        payload = dict(self.payload)
        object.__setattr__(self, "event_type", event_type)
        object.__setattr__(self, "published_at", published_at)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(
            self,
            "event_id",
            _event_id(
                event_type,
                self.entity_id,
                published_at,
                self.source_observation_id,
                payload,
            ),
        )


@dataclass(frozen=True)
class EventExtraction:
    """Normalized events plus the rows excluded for missing provenance."""

    events: tuple[EventRecord, ...]
    skipped_no_provenance: tuple[str, ...] = ()

    @property
    def skipped_count(self) -> int:
        return len(self.skipped_no_provenance)


@dataclass(frozen=True)
class EventFeatureReport:
    """The event slice of a feature vector for one entity and one ``as_of``."""

    entity_id: Optional[str]
    as_of: str
    features: dict[str, bool]
    provenance: dict[str, list[str]]
    skipped_no_provenance: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "as_of": self.as_of,
            "features": dict(sorted(self.features.items())),
            "provenance": {
                key: sorted(value) for key, value in sorted(self.provenance.items())
            },
            "skipped_no_provenance": sorted(self.skipped_no_provenance),
        }


def normalize_event(row: Mapping[str, Any]) -> EventRecord:
    """Build one :class:`EventRecord`, validating type, time, and provenance."""

    if not isinstance(row, Mapping):
        raise EventError(f"event row must be a mapping, got {type(row).__name__}")
    payload = row.get("payload")
    if payload is None:
        payload = {}
    return EventRecord(
        event_type=row.get("event_type"),  # type: ignore[arg-type]
        entity_id=row.get("entity_id"),  # type: ignore[arg-type]
        published_at=row.get("published_at"),  # type: ignore[arg-type]
        source_observation_id=row.get("source_observation_id"),  # type: ignore[arg-type]
        payload=payload,
    )


def _skip_label(row: Mapping[str, Any]) -> str:
    event_type = str(row.get("event_type", "")).strip()
    entity_id = str(row.get("entity_id", "")).strip()
    try:
        published = _aware_datetime(row.get("published_at")).isoformat()
    except EventError:
        published = str(row.get("published_at", "")).strip()
    return f"{event_type}:{entity_id}:{published}"


def extract_events(rows: Iterable[Mapping[str, Any]]) -> EventExtraction:
    """Normalize rows, sorting events and counting provenance-less rows."""

    events: list[EventRecord] = []
    skipped: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise EventError(f"event row must be a mapping, got {type(row).__name__}")
        try:
            events.append(normalize_event(row))
        except MissingProvenance:
            skipped.append(_skip_label(row))
    events.sort(key=lambda event: (event.published_at, event.event_id))
    return EventExtraction(
        events=tuple(events),
        skipped_no_provenance=tuple(sorted(skipped)),
    )


def events_from_observations(
    observations: Iterable[Observation],
) -> list[dict[str, Any]]:
    """Turn tagged observations (``value["event_type"]``) into event rows."""

    rows: list[dict[str, Any]] = []
    for observation in observations:
        if not isinstance(observation.value, Mapping):
            continue
        if not observation.value.get("event_type"):
            continue
        rows.append(
            {
                "event_type": observation.value["event_type"],
                "entity_id": observation.entity_id,
                "published_at": observation.published_at,
                "source_observation_id": observation.id,
                "payload": dict(observation.value),
            }
        )
    return rows


def _validate_windows(windows: Mapping[str, Any]) -> dict[str, int]:
    if not isinstance(windows, Mapping):
        raise EventError("event windows must be a mapping of event_type to days")
    unknown = sorted(set(windows) - set(EVENT_TYPES))
    if unknown:
        raise EventError(f"unknown event_type in event windows: {unknown[0]!r}")
    missing = [event_type for event_type in EVENT_TYPES if event_type not in windows]
    if missing:
        raise EventError(f"event windows missing event_type {missing[0]!r}")
    resolved: dict[str, int] = {}
    for event_type in EVENT_TYPES:
        value = windows[event_type]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise EventError(
                f"event window for {event_type!r} must be a positive integer, got {value!r}"
            )
        resolved[event_type] = value
    return resolved


def load_event_windows(settings: Settings) -> dict[str, int]:
    """Resolve window lengths from ``[data.analysis.event_windows]``.

    A missing key falls back to :data:`DEFAULT_EVENT_WINDOWS_DAYS`; a configured
    key always wins, so the flag name and its window follow configuration.
    """

    section = settings.data.get(CONFIG_SECTION, {})
    if not isinstance(section, Mapping):
        raise EventError(f"data.{CONFIG_SECTION} must be a mapping")
    configured = section.get(CONFIG_KEY, {})
    if not isinstance(configured, Mapping):
        raise EventError(f"data.{CONFIG_SECTION}.{CONFIG_KEY} must be a mapping")
    merged: dict[str, Any] = dict(DEFAULT_EVENT_WINDOWS_DAYS)
    merged.update(dict(configured))
    return _validate_windows(merged)


def compute_event_features(
    rows: Iterable[Mapping[str, Any]],
    *,
    as_of: datetime,
    windows: Mapping[str, int],
    entity_id: Optional[str] = None,
) -> EventFeatureReport:
    """Return the event-window flags visible to ``as_of``.

    The same rows and the same ``as_of`` always produce the same flag vector and
    provenance. Rows published after ``as_of`` are extracted but never visible;
    rows without provenance are counted in ``skipped_no_provenance``.
    """

    stamp = _require_aware(as_of, "as_of")
    resolved = _validate_windows(windows)
    extraction = extract_events(rows)
    visible = [
        event
        for event in extraction.events
        if event.published_at <= stamp
        and (entity_id is None or event.entity_id == entity_id)
    ]

    features: dict[str, bool] = {}
    provenance: dict[str, list[str]] = {}
    for event_type in EVENT_TYPES:
        window = resolved[event_type]
        cutoff = stamp - timedelta(days=window)
        active = [
            event
            for event in visible
            if event.event_type == event_type and event.published_at >= cutoff
        ]
        if not active:
            continue
        name = f"event_{event_type}_{window}d"
        features[name] = True
        provenance[name] = sorted(event.source_observation_id for event in active)

    return EventFeatureReport(
        entity_id=entity_id,
        as_of=stamp.isoformat(),
        features=features,
        provenance=provenance,
        skipped_no_provenance=list(extraction.skipped_no_provenance),
    )
