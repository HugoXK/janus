"""The scheduled thesis-alert job (#441).

The alert engine is the contract: ``evaluate_alerts`` decides what fires, in
what order, and which candidates are skipped for want of a citation or held down
by a cooldown; ``record_alerts`` advances ``alert_state`` idempotently. This
module only turns the schedule's three rule keys into ``AlertRule`` values, calls
those two functions at the run instant, and renders one document. No alert kind,
severity, ordering or cooldown is computed here.

The document is a pure function of ``(store, as_of, knobs)``: it carries no
``recorded`` count, because that number describes the store's reaction and
legitimately differs between two replays of the same instant. The run-log line
carries it instead, where "what this run did to the store" belongs.
"""

from __future__ import annotations

from datetime import datetime
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..memory.alerts import AlertRule, evaluate_alerts, record_alerts
from ..memory.store import JanusStore
from .schedule import _iso_z

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .schedule import BriefSchedule

JOB = "thesis-alert"


def _rules(schedule: "BriefSchedule", entities: tuple[str, ...]) -> list[AlertRule]:
    """One rule per configured kind, over the entities the file names.

    ``AlertRule`` validates the kind against ``ALERT_KINDS`` and refuses an empty
    entity list, so a rule the engine cannot evaluate is a typed refusal here
    rather than a silently ignored line in the document.
    """

    cooldown_seconds = schedule.alert_cooldown_minutes * 60
    return [
        AlertRule(
            kind=kind,
            entity_ids=list(entities),
            cooldown_seconds=cooldown_seconds,
            min_severity=schedule.alert_min_severity,
        )
        for kind in schedule.alert_kinds
    ]


def build_alert_document(
    store: JanusStore,
    schedule: "BriefSchedule",
    *,
    as_of: datetime,
    entities: tuple[str, ...],
) -> tuple[dict[str, Any], dict[str, Any], Callable[[], dict[str, int]]]:
    """Build one run's document, its log counts, and the commit to run after it.

    The third element is the store effect, deferred: rendering must not advance
    ``alert_state``, because a render whose write then fails would have recorded
    an alert that no document carries (#536).
    """

    rules = _rules(schedule, entities)
    batch = evaluate_alerts(store, rules, as_of=as_of)
    payload = {
        "as_of": _iso_z(as_of),
        "job": JOB,
        "rules": [
            {
                "kind": rule.kind,
                "entities": list(rule.entity_ids),
                "cooldown_seconds": rule.cooldown_seconds,
                "min_severity": rule.min_severity,
            }
            for rule in rules
        ],
        # The engine's order, untouched: re-sorting here would make the document
        # disagree with the batch that was recorded.
        "alerts": [
            {
                "kind": alert.rule_kind,
                "entity_id": alert.entity_id,
                "fired_at": _iso_z(alert.fired_at),
                "citations": list(alert.citations),
                "explain": alert.explain,
            }
            for alert in batch.alerts
        ],
        "counts": {
            "alerts": len(batch.alerts),
            "skipped_no_citation": batch.skipped_no_citation,
            "suppressed_by_cooldown": batch.suppressed_by_cooldown,
        },
    }
    def commit() -> dict[str, int]:
        """Advance ``alert_state`` — but only once the document is on disk.

        The scheduler calls this after a successful write and never before, so a
        failed attempt leaves no row behind to suppress its own retry (#536).
        The stamp is the run instant rather than the clock, so a replay of one
        instant inserts nothing and the document stays byte-identical.
        """

        return {"recorded": record_alerts(store, batch, recorded_at=as_of)}

    return payload, {
        "alerts": len(batch.alerts),
        "suppressed": batch.suppressed_by_cooldown,
    }, commit


__all__ = ["JOB", "build_alert_document"]
