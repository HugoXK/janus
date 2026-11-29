from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from janus.analysis.consensus import (
    ConsensusFormatError,
    ConsensusNotFoundError,
    ConsensusStore,
)
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
_SECOND = timedelta(seconds=1)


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


def test_latest_answers_the_clock_the_mode_names() -> None:
    # Published 2026-03-01, imported 2026-03-05: at 2026-03-03 the world knew
    # the number, this system had not ingested it yet.
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    observed = datetime(2026, 3, 5, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=observed)

    between = datetime(2026, 3, 3, tzinfo=timezone.utc)
    published_points = consensus.latest("ACME", as_of=between)
    observed_points = consensus.latest("ACME", as_of=between, mode="observed")

    assert len(published_points) == 3
    assert observed_points == []
    assert published_points[0].published_at == published


def test_observed_mode_sees_the_point_once_it_is_imported() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    observed = datetime(2026, 3, 5, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=observed)

    # The boundary is inclusive on the observation clock.
    before = consensus.latest("ACME", as_of=observed - _SECOND, mode="observed")
    at = consensus.latest("ACME", as_of=observed, mode="observed")

    assert before == []
    assert len(at) == 3
    assert all(point.observed_at == observed for point in at)


def test_require_names_the_clock_that_was_empty() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    published = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    observed = datetime(2026, 3, 5, tzinfo=timezone.utc)
    payload = _payload()
    payload["published_at"] = published.isoformat()
    consensus.import_snapshot(payload, observed_at=observed)

    as_of = datetime(2026, 3, 3, tzinfo=timezone.utc)
    with pytest.raises(ConsensusNotFoundError) as error:
        consensus.require("ACME", as_of=as_of, mode="observed")
    assert "observed at" in str(error.value)
    assert "published at" not in str(error.value)

    assert len(consensus.require("ACME", as_of=as_of)) == 3


def test_history_respects_the_mode_as_well() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    first = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
    second = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
    imported = datetime(2026, 3, 5, tzinfo=timezone.utc)
    for published, eps in ((first, 1.20), (second, 1.32)):
        payload = _payload(eps)
        payload["published_at"] = published.isoformat()
        consensus.import_snapshot(payload, observed_at=imported)

    as_of = datetime(2026, 3, 3, tzinfo=timezone.utc)
    published_history = consensus.history(
        "ACME", as_of=as_of, metric="eps", period="2026Q1"
    )
    observed_history = consensus.history(
        "ACME", as_of=as_of, metric="eps", period="2026Q1", mode="observed"
    )

    assert [point.published_at for point in published_history] == [first, second]
    assert observed_history == []

    later = datetime(2026, 3, 6, tzinfo=timezone.utc)
    observed_later = consensus.history(
        "ACME", as_of=later, metric="eps", period="2026Q1", mode="observed"
    )
    assert [point.published_at for point in observed_later] == [first, second]


def test_unknown_mode_is_rejected_before_any_query() -> None:
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    with pytest.raises(ValueError, match="mode must be 'published' or 'observed'"):
        consensus.latest("ACME", as_of=T0, mode="knowable")
    with pytest.raises(ValueError, match="mode must be 'published' or 'observed'"):
        consensus.history(
            "ACME", as_of=T0, metric="eps", period="2026Q1", mode="knowable"
        )


def test_identical_points_in_one_snapshot_collapse_to_one_id() -> None:
    # Content-addressed ids make duplicates the same row; pinned so the collapse
    # is a documented property rather than a surprise.
    store = JanusStore(":memory:")
    consensus = ConsensusStore(store)
    payload = _payload()
    payload["points"].append(
        {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": 1.20}
    )

    points = consensus.import_snapshot(payload)

    assert len(points) == 3
    count = store.connection.execute("SELECT COUNT(*) FROM consensus_point").fetchone()[0]
    assert count == 3


def test_reimport_is_idempotent_across_two_store_handles(tmp_path) -> None:
    # The #207 lesson: idempotency has to hold across connections on one file,
    # not only across two calls on one connection.
    path = tmp_path / "janus.sqlite"
    first_store = JanusStore(str(path))
    first = ConsensusStore(first_store).import_snapshot(_payload())
    first_store.close()

    second_store = JanusStore(str(path))
    try:
        second = ConsensusStore(second_store).import_snapshot(_payload())
        stored = second_store.connection.execute(
            "SELECT observed_at FROM consensus_point WHERE id = ?", (first[0].id,)
        ).fetchone()
        count = second_store.connection.execute(
            "SELECT COUNT(*) FROM consensus_point"
        ).fetchone()[0]
    finally:
        second_store.close()

    assert [point.id for point in first] == [point.id for point in second]
    assert count == 3
    assert datetime.fromisoformat(stored["observed_at"]) == first[0].observed_at
