"""Watchlists and event-driven alerts with citations and cooldowns.

The module is a read path: ``evaluate_alerts`` never writes. A caller that wants
the cooldown to survive a rerun hands the returned batch to ``record_alerts``;
``alert_state`` is append-only and is the only alert history this build keeps.

An alert is impossible without a citation. Every candidate carries ids that must
resolve, at ``as_of``, through ``JanusStore.get_observation`` or
``JanusStore.get_thesis``; an unresolvable candidate is counted in
``skipped_no_citation`` instead of being emitted with an empty citation list.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Sequence

from ..thesis.lifecycle import ThesisLifecycle
from .conflicts import scan_store
from .models import Observation, ObservationKind, Thesis
from .store import JanusStore

ALERT_KINDS = ("earnings", "filing", "conflict", "drift", "thesis_change")


class AlertRuleError(ValueError):
    """An alert rule names an event kind this build cannot evaluate."""

    def __init__(self, kind: object) -> None:
        self.kind = kind
        super().__init__(
            f"unknown alert kind: {kind!r}; expected one of {', '.join(ALERT_KINDS)}"
        )


def _require_aware(value: datetime, name: str = "as_of") -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Watchlist:
    name: str
    entity_ids: list[str]
    created_at: datetime

    def __post_init__(self) -> None:
        if not str(self.name).strip():
            raise ValueError("watchlist name is required")
        if not self.entity_ids:
            raise ValueError("watchlist entity_ids must not be empty")
        object.__setattr__(self, "created_at", _require_aware(self.created_at, "created_at"))


@dataclass(frozen=True)
class AlertRule:
    kind: str
    entity_ids: list[str]
    cooldown_seconds: int = 0
    min_severity: float = 0.0

    def __post_init__(self) -> None:
        if self.kind not in ALERT_KINDS:
            raise AlertRuleError(self.kind)
        if self.cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be >= 0")
        if not self.entity_ids:
            raise ValueError("entity_ids must not be empty")
        object.__setattr__(self, "min_severity", float(self.min_severity))


@dataclass(frozen=True)
class Alert:
    rule_kind: str
    entity_id: str
    fired_at: datetime
    citations: list[str]
    explain: str


@dataclass(frozen=True)
class AlertBatch:
    alerts: list[Alert]
    skipped_no_citation: int = 0
    suppressed_by_cooldown: int = 0


@dataclass(frozen=True)
class _Event:
    kind: str
    entity_id: str
    fired_at: datetime
    citations: tuple[str, ...]
    severity: float
    explain: str


def save_watchlist(store: JanusStore, watchlist: Watchlist) -> None:
    """Insert or replace one named watchlist."""

    store.connection.execute(
        "INSERT OR REPLACE INTO watchlists(name, entity_ids, created_at) VALUES (?, ?, ?)",
        (
            watchlist.name,
            json.dumps(watchlist.entity_ids, separators=(",", ":")),
            watchlist.created_at.isoformat(),
        ),
    )
    store.connection.commit()


def get_watchlist(store: JanusStore, name: str) -> Optional[Watchlist]:
    row = store.connection.execute(
        "SELECT name, entity_ids, created_at FROM watchlists WHERE name = ?", (name,)
    ).fetchone()
    if row is None:
        return None
    return Watchlist(
        name=row["name"],
        entity_ids=list(json.loads(row["entity_ids"])),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


def list_watchlists(store: JanusStore) -> list[Watchlist]:
    rows = store.connection.execute(
        "SELECT name, entity_ids, created_at FROM watchlists ORDER BY name"
    ).fetchall()
    return [
        Watchlist(
            name=row["name"],
            entity_ids=list(json.loads(row["entity_ids"])),
            created_at=datetime.fromisoformat(row["created_at"]),
        )
        for row in rows
    ]


def _observation_event_kind(observation: Observation) -> Optional[str]:
    if observation.kind is ObservationKind.filing:
        return "filing"
    label = str(observation.value.get("event", "")).strip().lower()
    if label in ("earnings", "filing", "drift"):
        return label
    if observation.value.get("drift"):
        return "drift"
    fact = str(observation.value.get("fact", "")).strip().lower()
    if observation.kind is ObservationKind.fundamental and fact in (
        "eps",
        "revenue",
        "earnings",
    ):
        return "earnings"
    return None


def _observation_severity(observation: Observation) -> float:
    value = observation.value.get("severity")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        severity = float(value)
        if math.isfinite(severity) and 0.0 <= severity <= 1.0:
            return severity
    return max(0.0, min(1.0, float(observation.confidence)))


def _observation_events(
    store: JanusStore, entity_id: str, kind: str, as_of: datetime
) -> list[_Event]:
    events: list[_Event] = []
    for observation in store.query_observations_as_of(entity_id, as_of, mode="published"):
        if _observation_event_kind(observation) != kind:
            continue
        events.append(
            _Event(
                kind=kind,
                entity_id=entity_id,
                fired_at=observation.published_at,
                citations=(observation.id,),
                severity=_observation_severity(observation),
                explain=(
                    f"{kind} event for {entity_id} from {observation.source} "
                    f"published {observation.published_at.isoformat()}; "
                    f"citation={observation.id}"
                ),
            )
        )
    return events


def _conflict_events(store: JanusStore, entity_id: str, as_of: datetime) -> list[_Event]:
    events: list[_Event] = []
    for group in scan_store(store, entity_id, as_of):
        citations = tuple(sorted(value.observation_id for value in group.values))
        fired_at = max(value.published_at for value in group.values)
        events.append(
            _Event(
                kind="conflict",
                entity_id=entity_id,
                fired_at=fired_at,
                citations=citations,
                severity=1.0,
                explain=(
                    f"conflict for {entity_id} across {len(citations)} observations "
                    f"({group.resolution}): {group.reason}"
                ),
            )
        )
    return events


def _thesis_change_events(store: JanusStore, entity_id: str, as_of: datetime) -> list[_Event]:
    events: list[_Event] = []
    lifecycle = ThesisLifecycle(store)
    for thesis in _theses_as_of(store, as_of):
        if thesis.entity_id != entity_id:
            continue
        # The row's status is the mutable current one; only the lifecycle log can
        # say what was visible at ``as_of``. No log means no recorded change, so
        # the thesis contributes no event (and a later row write cannot add one).
        history = lifecycle.report(thesis.id, as_of=as_of).history
        if not history:
            continue
        change = history[-1]
        if change.status.value == "active":
            continue
        citations = tuple(sorted(ref.observation_id for ref in change.evidence))
        events.append(
            _Event(
                kind="thesis_change",
                entity_id=entity_id,
                fired_at=change.as_of,
                citations=citations,
                severity=1.0,
                explain=(
                    f"thesis {thesis.id} for {entity_id} is {change.status.value} "
                    f"since {change.as_of.isoformat()}"
                ),
            )
        )
    return events


def _theses_as_of(store: JanusStore, as_of: datetime) -> list[Thesis]:
    return [thesis for thesis in store.list_theses() if thesis.as_of <= as_of]


def _events_for(
    store: JanusStore, entity_id: str, kind: str, as_of: datetime
) -> list[_Event]:
    if kind in ("earnings", "filing", "drift"):
        return _observation_events(store, entity_id, kind, as_of)
    if kind == "conflict":
        return _conflict_events(store, entity_id, as_of)
    if kind == "thesis_change":
        return _thesis_change_events(store, entity_id, as_of)
    raise AlertRuleError(kind)


def _citation_visible(store: JanusStore, citation: str, as_of: datetime) -> bool:
    observation = store.get_observation(citation)
    if observation is not None:
        if observation.published_at > as_of:
            return False
        if observation.valid_from is not None and observation.valid_from > as_of:
            return False
        if observation.valid_to is not None and observation.valid_to <= as_of:
            return False
        return True
    thesis = store.get_thesis(citation)
    if thesis is not None:
        return thesis.as_of <= as_of
    return False


def _last_recorded(
    store: JanusStore, kind: str, entity_id: str, as_of: datetime
) -> Optional[datetime]:
    """The latest row for this key recorded *before* ``as_of``.

    Rows whose ``recorded_at`` equals ``as_of`` are this run's own output: a
    replay at one instant must reproduce its batch, not read its first attempt
    back as history and suppress it (`#535`).
    """
    row = store.connection.execute(
        "SELECT fired_at FROM alert_state WHERE kind = ? AND entity_id = ? "
        "AND fired_at <= ? AND recorded_at < ? ORDER BY fired_at DESC LIMIT 1",
        (kind, entity_id, as_of.isoformat(), as_of.isoformat()),
    ).fetchone()
    return datetime.fromisoformat(row["fired_at"]) if row is not None else None


def evaluate_alerts(
    store: JanusStore,
    rules: Sequence[AlertRule] = (),
    as_of: Optional[datetime] = None,
) -> AlertBatch:
    """Evaluate ``rules`` at ``as_of`` without writing anything.

    Candidate events come from observations (``filing``, ``earnings``, ``drift``
    markers), conflict groups, and non-active theses. Results are ordered by
    ``(fired_at desc, kind, entity_id)``; rerunning the same store and boundary
    returns the same batch.
    """

    if as_of is None:
        raise ValueError("as_of must be timezone-aware")
    clock = _require_aware(as_of)
    rules = tuple(rules)
    candidates: dict[tuple[str, str, datetime, tuple[str, ...]], _Event] = {}
    for rule in rules:
        for entity_id in rule.entity_ids:
            for event in _events_for(store, entity_id, rule.kind, clock):
                if event.fired_at > clock:
                    continue
                candidate_key = (
                    event.kind,
                    event.entity_id,
                    event.fired_at,
                    event.citations,
                )
                candidates.setdefault(candidate_key, event)

    # Two stable passes, because a single reverse sort would also reverse the
    # kind/entity tie-breaks: first the documented ascending tie-breaks, then
    # ``fired_at`` descending.
    ordered = sorted(candidates.values(), key=lambda event: (event.kind, event.entity_id))
    ordered = sorted(ordered, key=lambda event: event.fired_at, reverse=True)

    alerts: list[Alert] = []
    skipped = 0
    suppressed = 0
    last_emitted: dict[tuple[str, str], datetime] = {}
    seen_alerts: set[tuple[str, str, datetime, tuple[str, ...]]] = set()
    for event in ordered:
        rule = next(
            rule
            for rule in rules
            if rule.kind == event.kind and event.entity_id in rule.entity_ids
        )
        if event.severity < float(rule.min_severity):
            continue
        if not event.citations or not all(
            _citation_visible(store, citation, clock) for citation in event.citations
        ):
            skipped += 1
            continue

        cool_key = (event.kind, event.entity_id)
        previous = last_emitted.get(cool_key) or _last_recorded(
            store, *cool_key, clock
        )
        if previous is not None:
            if event.fired_at == previous:
                # The candidate *is* the alert already on record. The cooldown
                # then waits from that alert, so a plain re-evaluation of one
                # event re-emits it only once the wall clock has cleared the
                # window; nothing here depends on where the event sits inside
                # ``as_of``.
                elapsed = (clock - previous).total_seconds()
            else:
                # Two distinct alerts: the cooldown decides on the gap between
                # them, never on how far ``as_of`` sits past either one. Events
                # are visited newest first, so the gap can be negative.
                elapsed = abs((event.fired_at - previous).total_seconds())
            if elapsed < rule.cooldown_seconds:
                suppressed += 1
                continue

        alert_key = (event.kind, event.entity_id, event.fired_at, event.citations)
        if alert_key in seen_alerts:
            continue
        seen_alerts.add(alert_key)
        last_emitted[cool_key] = event.fired_at
        alerts.append(
            Alert(
                rule_kind=event.kind,
                entity_id=event.entity_id,
                fired_at=event.fired_at,
                citations=list(event.citations),
                explain=event.explain,
            )
        )

    return AlertBatch(
        alerts=alerts,
        skipped_no_citation=skipped,
        suppressed_by_cooldown=suppressed,
    )


def record_alerts(
    store: JanusStore,
    batch: AlertBatch,
    *,
    recorded_at: Optional[datetime] = None,
) -> int:
    """Append a batch to ``alert_state`` and return the number of new rows.

    ``recorded_at`` defaults to the newest alert time in the batch, never to the
    wall clock, so replaying a batch is deterministic. Rows are append-only; an
    alert already recorded for the same ``(kind, entity_id, fired_at)`` is a
    no-op.
    """

    if not batch.alerts:
        return 0
    stamp = recorded_at
    if stamp is None:
        stamp = max(alert.fired_at for alert in batch.alerts)
    stamp = _require_aware(stamp, "recorded_at")

    inserted = 0
    for alert in batch.alerts:
        cursor = store.connection.execute(
            "INSERT OR IGNORE INTO alert_state"
            "(kind, entity_id, fired_at, citations, explain, recorded_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                alert.rule_kind,
                alert.entity_id,
                _require_aware(alert.fired_at).isoformat(),
                json.dumps(alert.citations, separators=(",", ":")),
                alert.explain,
                stamp.isoformat(),
            ),
        )
        inserted += max(cursor.rowcount, 0)
    store.connection.commit()
    return inserted
