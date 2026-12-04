from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from janus.analysis.feature_store import FeatureConflict, FeatureStore
from janus.memory.store import JanusStore


def test_feature_store_reads_and_writes_are_thread_safe(tmp_path) -> None:
    store = JanusStore(tmp_path / "janus.db")
    features = FeatureStore(store)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def writer(index: int) -> str:
        as_of = start + timedelta(days=index)
        return features.materialize(
            "ACME", as_of, {"close": 100.0 + index, "feature_version": "v1"}
        )

    def reader(index: int) -> dict:
        as_of = start + timedelta(days=index % 16)
        return features.get("ACME", as_of)

    with ThreadPoolExecutor(max_workers=8) as pool:
        writes = list(pool.map(writer, range(16)))
        reads = list(pool.map(reader, range(64)))

    assert len([value for value in writes if value]) == 16
    assert all(isinstance(value, dict) for value in reads)
    latest = features.get("ACME", start + timedelta(days=15))
    assert latest["close"] == 115.0


def test_materialize_checks_and_writes_in_one_lock_window(monkeypatch, tmp_path) -> None:
    """#402 N2: the conflict check and the write are one critical section.

    Two writers of different vectors at the same key must not both pass a check
    that was released before the write; a counted lock acquisition is how this
    test sees the window without a timing race.
    """

    store = JanusStore(tmp_path / "janus.db")
    features = FeatureStore(store)
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    features.materialize("ACME", as_of, {"close": 100.0}, source_hash="src-1")

    real_locked = store.locked
    acquisitions: list[int] = []

    @contextlib.contextmanager
    def counting_locked():
        acquisitions.append(1)
        with real_locked():
            yield store

    monkeypatch.setattr(store, "locked", counting_locked)

    features.materialize(
        "ACME", as_of, {"close": 101.0}, source_hash="src-2", allow_revision=True
    )
    assert len(acquisitions) == 1, "the revision path must take one window"

    acquisitions.clear()
    with pytest.raises(FeatureConflict):
        features.materialize("ACME", as_of, {"close": 102.0}, source_hash="src-3")
    assert len(acquisitions) == 1, "the conflict path must take one window"
