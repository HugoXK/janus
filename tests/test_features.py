from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from janus.analysis.feature_store import FeatureConflict, FeatureStore
from janus.analysis.features import compute_features, features_hash
from janus.analysis.indicators import relative_strength
from janus.memory.store import JanusStore


def _prices() -> pd.DataFrame:
    index = pd.date_range("2025-01-01", periods=260, freq="D")
    close = pd.Series(np.linspace(100, 200, 260), index=index)
    return pd.DataFrame(
        {
            "close": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "volume": 1000.0,
        },
        index=index,
    )


def test_compute_features_is_deterministic_and_point_in_time() -> None:
    prices = _prices()
    benchmark = pd.Series(100.0, index=prices.index)
    breadth = pd.Series(0.7, index=prices.index)
    as_of = datetime(2025, 6, 1, tzinfo=timezone.utc)

    features = compute_features(
        prices, benchmark=benchmark, breadth=breadth, as_of=as_of
    )
    again = compute_features(
        prices, benchmark=benchmark, breadth=breadth, as_of=as_of
    )

    assert features == again
    assert features["feature_version"] == "v1"
    assert 0.0 <= features["rsi_14"] <= 100.0
    assert features["relative_strength_63"] > 1.0
    assert features["breadth"] == pytest.approx(0.7)
    expected_close = float(prices.loc[: pd.Timestamp("2025-06-01"), "close"].iloc[-1])
    assert features["close"] == pytest.approx(expected_close)


def test_compute_features_keeps_neutral_rsi_when_history_is_short() -> None:
    """#642: rsi() is NaN while warming up, so the 50.0 comes from _last()."""

    features = compute_features(_prices().iloc[:5])

    assert features["rsi_14"] == 50.0


def test_relative_strength_63_uses_only_the_trailing_window() -> None:
    """#622: the feature's name is its window, so older history must not move it."""

    index = pd.date_range("2025-01-01", periods=200, freq="D")
    asset = pd.Series(100.0, index=index)
    benchmark = pd.Series(50.0, index=index)
    benchmark.iloc[:137] = np.linspace(100.0, 50.0, 137)  # ratio 1.0 -> 0.5

    full = compute_features(pd.DataFrame({"close": asset}), benchmark=benchmark)
    tail = compute_features(
        pd.DataFrame({"close": asset.iloc[-63:]}), benchmark=benchmark.iloc[-63:]
    )

    assert tail["relative_strength_63"] == pytest.approx(1.0)
    assert full["relative_strength_63"] == pytest.approx(1.0)
    assert full["relative_strength_63"] == pytest.approx(tail["relative_strength_63"])

    altered = benchmark.copy()
    altered.iloc[:137] = np.linspace(80.0, 50.0, 137)  # a different earlier path
    after = compute_features(pd.DataFrame({"close": asset}), benchmark=altered)
    assert after["relative_strength_63"] == pytest.approx(1.0)


def test_relative_strength_63_starts_at_the_63rd_row_from_the_end() -> None:
    """#643: the window's first row is the normalisation base, both sides pinned."""

    index = pd.date_range("2025-01-01", periods=200, freq="D")
    asset = pd.Series(100.0, index=index)
    benchmark = pd.Series(50.0, index=index)
    benchmark.iloc[-64] = 200.0
    benchmark.iloc[-63] = 60.0

    tail = compute_features(
        pd.DataFrame({"close": asset.iloc[-63:]}), benchmark=benchmark.iloc[-63:]
    )
    full = compute_features(pd.DataFrame({"close": asset}), benchmark=benchmark)
    expected = float(relative_strength(asset.iloc[-63:], benchmark.iloc[-63:]).iloc[-1])

    assert expected == pytest.approx(1.2)
    assert tail["relative_strength_63"] == pytest.approx(expected)
    assert full["relative_strength_63"] == pytest.approx(expected)


def test_relative_strength_63_falls_back_to_all_rows_below_window() -> None:
    """#622: fewer than 63 rows means the whole available series, no exception."""

    index = pd.date_range("2025-01-01", periods=10, freq="D")
    asset = pd.Series(np.linspace(100.0, 110.0, 10), index=index)
    benchmark = pd.Series(np.linspace(50.0, 45.0, 10), index=index)

    direct = float(relative_strength(asset, benchmark).iloc[-1])
    features = compute_features(pd.DataFrame({"close": asset}), benchmark=benchmark)

    assert features["relative_strength_63"] == pytest.approx(direct)


def test_future_prices_do_not_change_an_as_of_feature() -> None:
    prices = _prices()
    as_of = datetime(2025, 6, 1, tzinfo=timezone.utc)
    baseline = compute_features(prices, as_of=as_of)

    spiked = prices.copy()
    spiked.loc[pd.Timestamp("2025-09-01"), "close"] = 10_000.0
    after_spike = compute_features(spiked, as_of=as_of)

    assert baseline["close"] == after_spike["close"]


def test_zero_price_does_not_raise() -> None:
    prices = _prices()
    prices.loc[prices.index[-1], "close"] = 0.0
    features = compute_features(prices)
    assert features["atr_14_pct"] == 0.0


def test_feature_store_rejects_rewriting_history() -> None:
    store = JanusStore(":memory:")
    feature_store = FeatureStore(store)
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)

    feature_store.materialize("ACME", as_of, {"close": 100.0})
    with pytest.raises(FeatureConflict):
        feature_store.materialize("ACME", as_of, {"close": 101.0})
    assert feature_store.get("ACME", as_of)["close"] == 100.0

    feature_store.materialize("ACME", as_of, {"close": 101.0}, allow_revision=True)
    assert feature_store.get("ACME", as_of)["close"] == 101.0


def test_feature_store_rejects_a_rewritten_source_hash() -> None:
    """#402 N1: provenance is identity, so a new source hash is a conflict."""

    store = JanusStore(":memory:")
    feature_store = FeatureStore(store)
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)

    feature_store.materialize("ACME", as_of, {"close": 100.0}, source_hash="src-1")
    with pytest.raises(FeatureConflict) as error:
        feature_store.materialize("ACME", as_of, {"close": 100.0}, source_hash="src-2")

    message = str(error.value)
    assert "src-1" in message and "src-2" in message
    assert "allow_revision" in message
    assert feature_store.snapshot("ACME", as_of)["source_hash"] == "src-1"

    feature_store.materialize(
        "ACME", as_of, {"close": 100.0}, source_hash="src-2", allow_revision=True
    )
    assert feature_store.snapshot("ACME", as_of)["source_hash"] == "src-2"


def test_features_hash_changes_with_values() -> None:
    first = {"close": 100.0, "rsi_14": 50.0}
    second = {"close": 101.0, "rsi_14": 50.0}
    assert features_hash(first) == features_hash(dict(first))
    assert features_hash(first) != features_hash(second)


def test_feature_store_is_point_in_time() -> None:
    store = JanusStore(":memory:")
    feature_store = FeatureStore(store)
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    second = datetime(2026, 2, 1, tzinfo=timezone.utc)

    digest = feature_store.materialize(
        "ACME", first, {"close": 100.0, "rsi_14": 50.0}, source_hash="src-1"
    )
    assert digest == features_hash({"close": 100.0, "rsi_14": 50.0})
    assert feature_store.get("ACME", first) == {"close": 100.0, "rsi_14": 50.0}

    feature_store.materialize("ACME", second, {"close": 110.0, "rsi_14": 60.0})
    assert feature_store.get("ACME", first)["close"] == 100.0
    assert feature_store.get("ACME", second)["close"] == 110.0
    assert feature_store.get("ACME", second, names=["close"]) == {"close": 110.0}

    history = feature_store.history("ACME", "close")
    assert [row["value"] for row in history] == [110.0, 100.0]


def test_allow_revision_rewrites_the_whole_vector() -> None:
    """A revision is an overwrite: a name the new payload dropped must go."""

    store = JanusStore(":memory:")
    feature_store = FeatureStore(store)
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)

    feature_store.materialize(
        "ACME", as_of, {"close": 100.0, "rsi_14": 50.0}, source_hash="src-1"
    )
    digest = feature_store.materialize(
        "ACME", as_of, {"close": 100.0}, source_hash="src-2", allow_revision=True
    )

    snapshot = feature_store.snapshot("ACME", as_of)
    assert snapshot is not None
    assert snapshot["features"] == {"close": 100.0}
    assert snapshot["features_hash"] == digest
    assert snapshot["features_hash"] == features_hash({"close": 100.0})
    assert snapshot["source_hash"] == "src-2"
    assert feature_store.get("ACME", as_of) == {"close": 100.0}


def test_allow_revision_replaces_a_disjoint_vector() -> None:
    store = JanusStore(":memory:")
    feature_store = FeatureStore(store)
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)

    feature_store.materialize("ACME", as_of, {"a": 1.0}, source_hash="src-a")
    digest = feature_store.materialize(
        "ACME", as_of, {"b": 2.0}, source_hash="src-b", allow_revision=True
    )

    snapshot = feature_store.snapshot("ACME", as_of)
    assert snapshot is not None
    assert snapshot["features"] == {"b": 2.0}
    assert snapshot["features_hash"] == digest
    assert snapshot["features_hash"] == features_hash({"b": 2.0})
    assert snapshot["source_hash"] == "src-b"
    with store.locked():
        names = {
            row["name"]
            for row in store.connection.execute(
                "SELECT name FROM feature_value WHERE entity_id = ?", ("ACME",)
            ).fetchall()
        }
    assert names == {"b"}

def test_history_order_is_total_because_as_of_is_unique() -> None:
    """N5: one `as_of` per `(entity, name, version)`, so there is no tie to break.

    `docs/DATA_MODEL.md` used to promise "newest first (ties by name)"; that
    tie cannot happen, because the primary key pins `as_of` inside one name's
    history. This test pins the order the code actually guarantees and the
    primary key that makes it total.
    """

    store = JanusStore(":memory:")
    feature_store = FeatureStore(store)
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    second = datetime(2026, 2, 1, tzinfo=timezone.utc)

    feature_store.materialize("ACME", first, {"close": 100.0})
    feature_store.materialize("ACME", second, {"close": 110.0})

    stamps = [row["as_of"] for row in feature_store.history("ACME", "close")]
    assert stamps == sorted(stamps, reverse=True)
    assert len(stamps) == len(set(stamps)) == 2

    # A second row at the same (entity, as_of, name, version) is not a tie the
    # ordering could break; the schema refuses it outright.
    with pytest.raises(sqlite3.IntegrityError):
        store.connection.execute(
            "INSERT INTO feature_value (entity_id, as_of, name, version, value,"
            " features_hash, source_hash, computed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ACME",
                first.isoformat(),
                "close",
                "v1",
                "100.0",
                features_hash({"close": 100.0}),
                "",
                first.isoformat(),
            ),
        )
