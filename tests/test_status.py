"""The shared store diagnosis (#840).

``GET /api/diagnosis`` and the desk's Data health line must agree on two
separate state machines: what is stored at a cut, and which panels are
materialized there.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from janus.analysis.feature_store import FeatureStore
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.status import store_status

REPO_ROOT = Path(__file__).resolve().parents[1]
APP = (REPO_ROOT / "core" / "janus" / "web" / "app.js").read_text(encoding="utf-8")

CUT = datetime(2026, 1, 2, tzinfo=timezone.utc)
CUT_ISO = "2026-01-02T00:00:00+00:00"


def _function(name: str) -> str:
    start = APP.index(f"function {name}")
    end = APP.index("\n}\n", start)
    return APP[start:end]


def _price(store: JanusStore, published_at: datetime, close: float = 10.0) -> None:
    store.insert_observation(
        Observation(
            id=f"price-{published_at.isoformat()}",
            entity_id="SPY",
            kind=ObservationKind.price,
            source="test",
            published_at=published_at,
            value={"close": close},
            raw_hash=f"hash-{published_at.isoformat()}",
        )
    )


def test_empty_store_reports_no_rows_and_no_panels() -> None:
    store = JanusStore(":memory:")
    try:
        status = store_status(store, CUT)
    finally:
        store.close()

    assert status["as_of"] == CUT_ISO
    assert status["observations"] == 0
    assert status["visible_observations"] == 0
    assert status["entities"] == 0
    assert status["latest_observation"] is None
    assert status["latest_price"] is None
    assert status["materialize_at"] == CUT_ISO
    assert status["panels"] == {"panel:market": None, "panel:sector": None}


def test_a_future_row_is_not_visible_at_the_cut() -> None:
    store = JanusStore(":memory:")
    try:
        _price(store, datetime(2026, 1, 1, tzinfo=timezone.utc))
        _price(store, datetime(2026, 1, 3, tzinfo=timezone.utc), close=11.0)
        status = store_status(store, CUT)
    finally:
        store.close()

    # The totals name the file; the visible fields name the cut. Materializing
    # at the future row would make the console's default read miss the vector.
    assert status["observations"] == 2
    assert status["visible_observations"] == 1
    assert status["latest_observation"] == "2026-01-01T00:00:00+00:00"
    assert status["latest_price"] == "2026-01-01T00:00:00+00:00"
    assert status["materialize_at"] == "2026-01-01T00:00:00+00:00"


def test_one_materialized_panel_keeps_the_other_missing() -> None:
    store = JanusStore(":memory:")
    try:
        digest = FeatureStore(store).materialize(
            "panel:market", CUT, {"regime": "risk-on"}
        )
        status = store_status(store, CUT)
    finally:
        store.close()

    assert status["panels"]["panel:market"] == {
        "as_of": CUT_ISO,
        "features_hash": digest,
    }
    assert status["panels"]["panel:sector"] is None


def test_health_line_reads_the_visible_cut_and_labels_a_sample() -> None:
    # There is no browser in the Python suite; this pins the desk's source-level
    # decision that the Data health line reads the shared diagnosis object.
    assert "/api/diagnosis" in APP
    body = _function("overviewHealth")

    assert "visible_observations" in body
    assert "missing" in body
    assert "not stored data" in body
    assert "data.marketSample" in body
