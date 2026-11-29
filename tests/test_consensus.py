from __future__ import annotations

from datetime import datetime, timezone

import pytest

from janus.analysis.consensus import (
    ConsensusFormatError,
    ConsensusStore,
)
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _payload(eps: float = 1.20) -> dict:
    return {
        "entity_id": "ACME",
        "source": "manual",
        "published_at": T0.isoformat(),
        "points": [
            {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": eps},
            {"kind": "estimate", "metric": "revenue", "period": "2026Q1", "value": 100.0},
            {
                "kind": "guidance",
                "metric": "eps",
                "period": "2026Q1",
                "low": 1.15,
                "high": 1.25,
            },
        ],
    }


def test_import_is_deterministic_and_idempotent() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = consensus.import_snapshot(_payload())
    second = consensus.import_snapshot(_payload())

    assert [point.id for point in first] == [point.id for point in second]
    assert len(first) == 3
    rows = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert rows == 3


def test_guidance_range_uses_midpoint_and_validates() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    points = consensus.import_snapshot(_payload())

    guidance = [point for point in points if point.kind == "guidance"]
    assert guidance[0].midpoint == pytest.approx(1.20)

    broken = _payload()
    broken["points"] = [
        {"kind": "guidance", "metric": "eps", "period": "2026Q1", "low": 2.0, "high": 1.0}
    ]
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(broken)


def test_naive_and_unknown_metric_are_explicit_errors() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    naive = _payload()
    naive["published_at"] = "2026-02-01T00:00:00"
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(naive)

    broken = _payload()
    broken["points"] = [
        {"kind": "estimate", "metric": "ebitda", "period": "2026Q1", "value": 1.0}
    ]
    with pytest.raises(ConsensusFormatError):
        consensus.import_snapshot(broken)


def test_reimport_keeps_the_first_observed_time() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = consensus.import_snapshot(_payload())[0]
    consensus.import_snapshot(_payload())

    stored = store.connection.execute(
        "SELECT observed_at FROM consensus_point WHERE id = ?", (first.id,)
    ).fetchone()
    assert datetime.fromisoformat(stored["observed_at"]) == first.observed_at
    count = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert count == 3
