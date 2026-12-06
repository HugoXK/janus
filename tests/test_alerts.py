from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from janus.memory.alerts import (
    ALERT_KINDS,
    AlertRule,
    AlertRuleError,
    Watchlist,
    evaluate_alerts,
    get_watchlist,
    record_alerts,
    save_watchlist,
)
from janus.memory.models import Observation, ObservationKind, Thesis, ThesisStatus
from janus.memory.migrations import LATEST_VERSION
from janus.memory.store import JanusStore
from janus.thesis.lifecycle import ThesisLifecycle

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SCHEMA_VERSION = LATEST_VERSION


def _obs(
    obs_id: str,
    *,
    entity_id: str = "ACME",
    kind: ObservationKind = ObservationKind.filing,
    published_at: datetime | None = None,
    value: dict | None = None,
    confidence: float = 1.0,
) -> Observation:
    return Observation(
        id=obs_id,
        entity_id=entity_id,
        kind=kind,
        source="fixture",
        published_at=published_at or T0,
        observed_at=published_at or T0,
        value=value or {"fact": "filing", "value": obs_id},
        confidence=confidence,
        raw_hash=f"hash:{obs_id}",
    )


def _thesis(
    thesis_id: str = "t1",
    *,
    entity_id: str = "ACME",
    status: ThesisStatus = ThesisStatus.broken,
    created_at: datetime | None = None,
) -> Thesis:
    return Thesis(
        id=thesis_id,
        entity_id=entity_id,
        horizon="1M",
        statement="ACME breaks down.",
        status=status,
        created_at=created_at or T0,
        as_of=created_at or T0,
    )


def _rule(kind: str = "filing", **kwargs) -> AlertRule:
    payload = {
        "kind": kind,
        "entity_ids": ["ACME"],
        "cooldown_seconds": 0,
        "min_severity": 0.0,
    }
    payload.update(kwargs)
    return AlertRule(**payload)


def test_alert_citations_must_resolve_at_as_of(monkeypatch) -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1"))

    batch = evaluate_alerts(store, rules=[_rule()], as_of=T0)
    assert [alert.citations for alert in batch.alerts] == [["f1"]]
    assert batch.skipped_no_citation == 0

    monkeypatch.setattr(store, "get_observation", lambda _id: None)
    skipped = evaluate_alerts(store, rules=[_rule()], as_of=T0)
    assert skipped.alerts == []
    assert skipped.skipped_no_citation == 1


def test_alert_with_future_citation_is_skipped() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1", published_at=T0 + timedelta(days=1)))

    batch = evaluate_alerts(store, rules=[_rule()], as_of=T0)
    assert batch.alerts == []
    assert batch.skipped_no_citation == 0


def test_cooldown_suppresses_within_the_window() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1", published_at=T0))
    store.insert_observation(_obs("f2", published_at=T0 + timedelta(seconds=30)))
    rule = _rule(cooldown_seconds=60)

    first = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(seconds=30))
    assert [alert.citations for alert in first.alerts] == [["f2"]]
    assert first.suppressed_by_cooldown == 1
    assert record_alerts(store, first) == 1

    before = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(seconds=59))
    assert before.alerts == []
    assert before.suppressed_by_cooldown == 2


def test_cooldown_boundary_allows_the_next_alert() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1", published_at=T0))
    rule = _rule(cooldown_seconds=60)

    first = evaluate_alerts(store, rules=[rule], as_of=T0)
    assert [alert.citations for alert in first.alerts] == [["f1"]]
    assert record_alerts(store, first) == 1

    before = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(seconds=59))
    assert before.alerts == []
    assert before.suppressed_by_cooldown == 1

    boundary = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(seconds=60))
    assert [alert.citations for alert in boundary.alerts] == [["f1"]]
    assert boundary.suppressed_by_cooldown == 0


def test_cooldown_does_not_depend_on_how_far_as_of_sits_past_the_events() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1", published_at=T0))
    store.insert_observation(_obs("f2", published_at=T0 + timedelta(seconds=30)))
    rule = _rule(cooldown_seconds=3600)

    near = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(seconds=30))
    far = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(days=1))

    assert [(alert.fired_at, alert.citations) for alert in near.alerts] == [
        (T0 + timedelta(seconds=30), ["f2"])
    ]
    assert [(alert.fired_at, alert.citations) for alert in far.alerts] == [
        (T0 + timedelta(seconds=30), ["f2"])
    ]
    assert near.suppressed_by_cooldown == 1
    assert far.suppressed_by_cooldown == 1


def test_cooldown_gap_is_measured_between_the_two_events_at_the_boundary() -> None:
    rule = _rule(cooldown_seconds=60)

    at_boundary = JanusStore(":memory:")
    at_boundary.insert_observation(_obs("f1", published_at=T0))
    at_boundary.insert_observation(_obs("f2", published_at=T0 + timedelta(seconds=60)))
    batch = evaluate_alerts(at_boundary, rules=[rule], as_of=T0 + timedelta(days=1))
    assert [alert.citations for alert in batch.alerts] == [["f2"], ["f1"]]
    assert batch.suppressed_by_cooldown == 0

    one_second_short = JanusStore(":memory:")
    one_second_short.insert_observation(_obs("f1", published_at=T0))
    one_second_short.insert_observation(_obs("f2", published_at=T0 + timedelta(seconds=59)))
    batch = evaluate_alerts(one_second_short, rules=[rule], as_of=T0 + timedelta(days=1))
    assert [alert.citations for alert in batch.alerts] == [["f2"]]
    assert batch.suppressed_by_cooldown == 1


def test_a_recorded_alert_suppresses_the_next_event_regardless_of_as_of() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1", published_at=T0))
    rule = _rule(cooldown_seconds=3600)
    first = evaluate_alerts(store, rules=[rule], as_of=T0)
    assert [alert.citations for alert in first.alerts] == [["f1"]]
    assert record_alerts(store, first) == 1

    store.insert_observation(_obs("f2", published_at=T0 + timedelta(seconds=30)))
    batch = evaluate_alerts(store, rules=[rule], as_of=T0 + timedelta(days=1))
    assert [alert.citations for alert in batch.alerts] == [["f1"]]
    assert batch.suppressed_by_cooldown == 1


def test_as_of_hides_future_events_and_order_is_deterministic() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("b1", entity_id="BETA", published_at=T0))
    store.insert_observation(_obs("a1", entity_id="ALPA", published_at=T0 + timedelta(hours=1)))
    store.insert_observation(
        _obs("a2", entity_id="ALPA", kind=ObservationKind.filing, published_at=T0 + timedelta(hours=2))
    )
    rules = [
        _rule(entity_ids=["BETA"]),
        _rule(entity_ids=["ALPA"]),
    ]

    partial = evaluate_alerts(store, rules=rules, as_of=T0 + timedelta(minutes=30))
    assert [(alert.rule_kind, alert.entity_id) for alert in partial.alerts] == [
        ("filing", "BETA")
    ]

    later = evaluate_alerts(store, rules=rules, as_of=T0 + timedelta(hours=3))
    assert [(alert.rule_kind, alert.entity_id, alert.citations) for alert in later.alerts] == [
        ("filing", "ALPA", ["a2"]),
        ("filing", "ALPA", ["a1"]),
        ("filing", "BETA", ["b1"]),
    ]
    assert later.alerts == evaluate_alerts(store, rules=rules, as_of=T0 + timedelta(hours=3)).alerts


def test_rule_validation_names_the_bad_input() -> None:
    assert ALERT_KINDS == ("earnings", "filing", "conflict", "drift", "thesis_change")

    with pytest.raises(AlertRuleError, match="sentiment"):
        _rule("sentiment")
    with pytest.raises(ValueError, match="cooldown_seconds"):
        _rule(cooldown_seconds=-1)
    with pytest.raises(ValueError, match="entity_ids"):
        _rule(entity_ids=[])


def test_naive_as_of_is_rejected() -> None:
    store = JanusStore(":memory:")
    naive = datetime(2026, 1, 1)
    with pytest.raises(ValueError, match="as_of must be timezone-aware"):
        evaluate_alerts(store, rules=[_rule()], as_of=naive)


def test_conflict_and_thesis_change_events_are_derived_from_the_store(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    store = JanusStore(":memory:")
    store.insert_observation(
        _obs(
            "rss",
            kind=ObservationKind.fundamental,
            value={"fact": "eps", "value": 1.0},
        )
    )
    store.insert_observation(
        _obs(
            "sec",
            kind=ObservationKind.fundamental,
            value={"fact": "eps", "value": 2.0},
        )
    )
    store.insert_thesis(_thesis("t1", status=ThesisStatus.active))
    ThesisLifecycle(store).transition(
        "t1",
        status="broken",
        reason="eps conflict",
        evidence=["rss", "sec"],
        as_of=T0,
    )

    batch = evaluate_alerts(
        store,
        rules=[_rule("conflict"), _rule("thesis_change")],
        as_of=T0,
    )
    by_kind = {alert.rule_kind: alert for alert in batch.alerts}
    assert sorted(by_kind["conflict"].citations) == ["rss", "sec"]
    assert "resolved" in by_kind["conflict"].explain
    assert sorted(by_kind["thesis_change"].citations) == ["rss", "sec"]
    assert by_kind["thesis_change"].fired_at == T0


def test_thesis_change_alert_uses_the_lifecycle_state_at_as_of(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1", published_at=T0))
    store.insert_thesis(_thesis("t1", status=ThesisStatus.active))
    transition_at = T0 + timedelta(days=10)
    ThesisLifecycle(store).transition(
        "t1",
        status="broken",
        reason="guidance cut",
        evidence=["f1"],
        as_of=transition_at,
    )

    before = evaluate_alerts(
        store,
        rules=[_rule("thesis_change")],
        as_of=T0 + timedelta(days=1),
    )
    assert before.alerts == []

    at = evaluate_alerts(
        store,
        rules=[_rule("thesis_change")],
        as_of=transition_at,
    )
    assert [
        (alert.rule_kind, alert.entity_id, alert.fired_at, alert.citations)
        for alert in at.alerts
    ] == [("thesis_change", "ACME", transition_at, ["f1"])]

    after = evaluate_alerts(
        store,
        rules=[_rule("thesis_change")],
        as_of=transition_at + timedelta(days=1),
    )
    assert after.alerts == at.alerts


def test_min_severity_filters_events() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(
        _obs("f1", value={"fact": "filing", "value": "10-K", "severity": 0.2})
    )

    assert evaluate_alerts(store, rules=[_rule(min_severity=0.5)], as_of=T0).alerts == []
    high = evaluate_alerts(store, rules=[_rule(min_severity=0.1)], as_of=T0)
    assert [alert.citations for alert in high.alerts] == [["f1"]]


def test_watchlist_round_trip_and_migration_are_idempotent() -> None:
    store = JanusStore(":memory:")
    assert store.schema_version == SCHEMA_VERSION

    watchlist = Watchlist(name="core", entity_ids=["ACME", "BETA"], created_at=T0)
    save_watchlist(store, watchlist)
    save_watchlist(store, watchlist)
    assert get_watchlist(store, "core") == watchlist

    store.init_schema()
    assert store.schema_version == SCHEMA_VERSION
    rows = store.connection.execute("SELECT COUNT(*) FROM watchlists").fetchone()
    assert rows[0] == 1

    tables = {
        str(row[0])
        for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {"watchlists", "alert_state"} <= tables


def test_alert_state_is_append_only() -> None:
    store = JanusStore(":memory:")
    store.insert_observation(_obs("f1"))
    batch = evaluate_alerts(store, rules=[_rule()], as_of=T0)
    assert record_alerts(store, batch) == 1

    row = store.connection.execute("SELECT * FROM alert_state").fetchone()
    assert json.loads(row["citations"]) == ["f1"]
    assert row["kind"] == "filing"
    assert row["entity_id"] == "ACME"

    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("UPDATE alert_state SET explain = 'rewritten'")
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute("DELETE FROM alert_state")
