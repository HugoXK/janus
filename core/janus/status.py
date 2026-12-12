"""One read of the store's state, shared by the console and the API.

The console draws materialized feature vectors, so "rows are stored" and "the
desk can draw" are two different state machines. ``GET /api/diagnosis`` serves
this object, so the desk and any other reader cannot drift into different
accounts of the same store.

Every read is cut at ``as_of``: a belief or forecast recorded after the cut is
not counted, a row published after it is not the latest, and a panel
materialized after it is not reported. ``observations`` is the exception: it
reports the file total beside the cut count ``visible_observations``, so a
reader can tell "nothing stored" from "nothing at this cut". Never writes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from .memory.store import JanusStore

#: The panels the desk draws, in display order.
PANELS: tuple[str, ...] = ("panel:market", "panel:sector")


def _counts(store: JanusStore, stamp: str) -> dict[str, int]:
    """Count the rows this cut can see, using the store's own visibility rules.

    ``theses``/``forecasts`` use the same predicates as ``list_theses`` and
    ``list_predictions``, so a count cannot report a row its endpoint hides;
    ``observations`` stays the file total beside ``visible_observations``.
    """

    queries: dict[str, tuple[str, tuple[str, ...]]] = {
        "observations": ("SELECT COUNT(*) FROM observation", ()),
        "theses": (
            "SELECT COUNT(*) FROM thesis WHERE as_of <= ? AND created_at <= ?",
            (stamp, stamp),
        ),
        "forecasts": ("SELECT COUNT(*) FROM prediction WHERE as_of <= ?", (stamp,)),
    }
    counts: dict[str, int] = {}
    for name, (sql, params) in queries.items():
        row = store.connection.execute(sql, params).fetchone()
        counts[name] = int(row[0]) if row is not None else 0
    return counts


def _latest(store: JanusStore, stamp: str, *, kind: Optional[str] = None) -> Optional[str]:
    if kind is None:
        sql = "SELECT MAX(published_at) FROM observation WHERE published_at <= ?"
        params: tuple[str, ...] = (stamp,)
    else:
        sql = (
            "SELECT MAX(published_at) FROM observation "
            "WHERE kind = ? AND published_at <= ?"
        )
        params = (kind, stamp)
    row = store.connection.execute(sql, params).fetchone()
    return str(row[0]) if row is not None and row[0] is not None else None


def _visible_observations(store: JanusStore, stamp: str) -> int:
    row = store.connection.execute(
        "SELECT COUNT(*) FROM observation WHERE published_at <= ?", (stamp,)
    ).fetchone()
    return int(row[0]) if row is not None else 0


def store_status(store: JanusStore, as_of: datetime) -> dict[str, Any]:
    """The store's counts and panels as one cut can see them.

    ``materialize_at`` is the newest visible price row, falling back to the cut
    when no price row exists. It is the instant a suggested materialization
    command should use: a panel computed after the cut would be invisible to
    this read.
    """

    from .analysis.feature_store import FeatureStore

    cut = as_of.astimezone(timezone.utc)
    stamp = cut.isoformat()
    counts = _counts(store, stamp)
    entities = store.entities_with_observations_as_of(cut)
    latest = _latest(store, stamp)
    latest_price = _latest(store, stamp, kind="price")
    features = FeatureStore(store)
    panels: dict[str, Optional[dict[str, str]]] = {}
    for panel in PANELS:
        snapshot = features.snapshot(panel, cut)
        panels[panel] = (
            None
            if snapshot is None
            else {
                "as_of": str(snapshot["as_of"]),
                "features_hash": str(snapshot["features_hash"]),
            }
        )
    return {
        "as_of": stamp,
        "observations": counts["observations"],
        "visible_observations": _visible_observations(store, stamp),
        "theses": counts["theses"],
        "forecasts": counts["forecasts"],
        "entities": len(entities),
        "latest_observation": latest,
        "latest_price": latest_price,
        "materialize_at": latest_price or stamp,
        "panels": panels,
    }
