from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from ..memory.entities import check_entity_id
from ..memory.models import utcnow
from ..memory.store import JanusStore
from .features import features_hash


class FeatureConflict(ValueError):
    """Raised when a historical feature materialization would be rewritten."""


def _normalize_as_of(as_of: datetime) -> str:
    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise ValueError("as_of must be timezone-aware")
    return as_of.astimezone(timezone.utc).isoformat()


class FeatureStore:
    """Point-in-time feature materialization.

    A feature row is keyed by ``(entity_id, as_of, name, version)``. Reads return
    the latest materialization at or before the requested time, so a later
    restatement never leaks into an earlier view.
    """

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def materialize(
        self,
        entity_id: str,
        as_of: datetime,
        features: dict[str, Any],
        *,
        version: str = "v1",
        source_hash: str = "",
        allow_revision: bool = False,
    ) -> str:
        entity_id = check_entity_id(entity_id)
        stamp = _normalize_as_of(as_of)
        digest = features_hash(features)

        computed_at = utcnow().isoformat()
        # ``feature_version`` is a label on the payload, not a stored feature, so
        # it is not part of the vector the revision replaces.
        names = [name for name in features if name != "feature_version"]
        rows = [
            (
                entity_id,
                stamp,
                name,
                version,
                json.dumps(features[name], sort_keys=True, default=str),
                digest,
                source_hash,
                computed_at,
            )
            for name in names
        ]
        # One critical section: the check and the write must not be separated, or
        # two writers of different vectors at the same key both pass a check that
        # was already stale and the upsert silently keeps the last one (#402 N2).
        with self.store.locked():
            with self.store.connection:
                existing = self.store.connection.execute(
                    """
                    SELECT DISTINCT features_hash, source_hash FROM feature_value
                    WHERE entity_id = ? AND as_of = ? AND version = ?
                    """,
                    (entity_id, stamp, version),
                ).fetchall()
                # Provenance is part of the stored identity: the same values with a
                # new ``source_hash`` name a different input snapshot, so they are a
                # conflict rather than an update (#402 N1).
                stored = {
                    (row["features_hash"], row["source_hash"]) for row in existing
                }
                if stored and stored != {(digest, source_hash)} and not allow_revision:
                    raise FeatureConflict(
                        f"features for {entity_id} at {stamp} ({version}) already "
                        f"exist with features_hash "
                        f"{sorted({row[0] for row in stored})} and source_hash "
                        f"{sorted({row[1] for row in stored})}; this call has "
                        f"features_hash {digest!r} and source_hash {source_hash!r}. "
                        "Pass a new version, the same source_hash, or "
                        "allow_revision=True to rewrite provenance"
                    )
                if allow_revision:
                    # A revision is an overwrite of the whole vector, not a
                    # patch of the names that happen to be in the new payload.
                    # Upserting alone leaves a dropped name behind with the old
                    # ``features_hash``/``source_hash``, so ``snapshot()`` then
                    # reports whichever row sorts first and the stored rows
                    # disagree with the hash they claim to have. Delete the
                    # names this payload no longer carries inside the same
                    # transaction as the rewrite.
                    self._delete_dropped(entity_id, stamp, version, names)
                self.store.connection.executemany(
                    """
                    INSERT INTO feature_value
                    (entity_id, as_of, name, version, value, features_hash, source_hash, computed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(entity_id, as_of, name, version) DO UPDATE SET
                        value = excluded.value,
                        features_hash = excluded.features_hash,
                        source_hash = excluded.source_hash,
                        computed_at = excluded.computed_at
                    """,
                    rows,
                )
        return digest

    def _delete_dropped(
        self,
        entity_id: str,
        stamp: str,
        version: str,
        names: list[str],
    ) -> None:
        """Remove the materialized names a revision payload no longer carries."""

        if names:
            placeholders = ",".join("?" for _ in names)
            sql = (
                "DELETE FROM feature_value "  # noqa: S608  # placeholders are ? markers; names travel as bound parameters
                "WHERE entity_id = ? AND as_of = ? AND version = ? "
                f"AND name NOT IN ({placeholders})"
            )
            params: list[object] = [entity_id, stamp, version, *names]
        else:
            # An empty vector is a legal overwrite: every stored name was
            # dropped, so the materialization holds no rows.
            sql = (
                "DELETE FROM feature_value "
                "WHERE entity_id = ? AND as_of = ? AND version = ?"
            )
            params = [entity_id, stamp, version]
        self.store.connection.execute(sql, params)

    def snapshot(
        self,
        entity_id: str,
        as_of: datetime,
        *,
        names: Optional[list[str]] = None,
        version: str = "v1",
    ) -> Optional[dict[str, Any]]:
        """Return the latest materialized features and their identity.

        The snapshot includes the materialization time and the stored
        ``features_hash`` so dashboards can cite the exact feature set they
        render instead of recomputing it from a partial read.
        """

        stamp = _normalize_as_of(as_of)
        with self.store.locked():
            latest = self.store.connection.execute(
                """
                SELECT MAX(as_of) FROM feature_value
                WHERE entity_id = ? AND version = ? AND as_of <= ?
                """,
                (entity_id, version, stamp),
            ).fetchone()[0]
            if latest is None:
                return None
            sql = (
                "SELECT name, value, features_hash, source_hash FROM feature_value "
                "WHERE entity_id = ? AND version = ? AND as_of = ?"
            )
            params: list[object] = [entity_id, version, latest]
            if names:
                placeholders = ",".join("?" for _ in names)
                sql += f" AND name IN ({placeholders})"
                params.extend(names)
            rows = self.store.connection.execute(sql, params).fetchall()
        features = {row["name"]: json.loads(row["value"]) for row in rows}
        digest = rows[0]["features_hash"] if rows else ""
        source = rows[0]["source_hash"] if rows else ""
        return {
            "as_of": latest,
            "features": features,
            "features_hash": digest,
            "source_hash": source,
        }

    def get(
        self,
        entity_id: str,
        as_of: datetime,
        *,
        names: Optional[list[str]] = None,
        version: str = "v1",
    ) -> dict[str, Any]:
        snapshot = self.snapshot(entity_id, as_of, names=names, version=version)
        return snapshot["features"] if snapshot else {}

    def history(
        self,
        entity_id: str,
        name: str,
        *,
        version: str = "v1",
        limit: int = 100,
        as_of: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Rows for one feature, newest first, optionally cut at ``as_of``.

        ``as_of=None`` keeps the full history; a value returns only rows
        published at or before that instant, so a caller can render the same
        view it would have seen then.

        ``as_of DESC`` is a total order: the primary key is
        ``(entity_id, as_of, name, version)`` and the query pins entity, name
        and version, so two returned rows never share an ``as_of`` and there is
        no tie to break.
        """

        cut = _normalize_as_of(as_of) if as_of is not None else None
        with self.store.locked():
            rows = self.store.connection.execute(
                """
                SELECT as_of, value, features_hash, source_hash, computed_at
                FROM feature_value
                WHERE entity_id = ? AND name = ? AND version = ?
                  AND (? IS NULL OR as_of <= ?)
                ORDER BY as_of DESC
                LIMIT ?
                """,
                (entity_id, name, version, cut, cut, limit),
            ).fetchall()
        return [
            {
                "as_of": row["as_of"],
                "value": json.loads(row["value"]),
                "features_hash": row["features_hash"],
                "source_hash": row["source_hash"],
                "computed_at": row["computed_at"],
            }
            for row in rows
        ]
