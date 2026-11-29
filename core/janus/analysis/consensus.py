from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from ..memory.models import utcnow
from ..memory.store import JanusStore

METRICS = frozenset({"eps", "revenue"})
KINDS = frozenset({"estimate", "guidance"})
REVISION_EPSILON = 1e-9

class ConsensusError(Exception):
    """Base class for consensus failures."""


class ConsensusFormatError(ConsensusError):
    """The input is not a complete, timezone-aware consensus snapshot."""

    def __init__(self, message: str) -> None:
        super().__init__(f"invalid consensus: {message}")


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ConsensusFormatError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ConsensusFormatError(f"{name} must be a non-empty string")
    return value.strip()


def _number(payload: Mapping[str, Any], name: str) -> float:
    try:
        number = float(payload[name])
    except (KeyError, TypeError, ValueError) as exc:
        raise ConsensusFormatError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ConsensusFormatError(f"{name} must be a finite number")
    return number


@dataclass(frozen=True)
class ConsensusPoint:
    id: str
    entity_id: str
    kind: str
    metric: str
    period: str
    value: Optional[float]
    low: Optional[float]
    high: Optional[float]
    published_at: datetime
    observed_at: datetime
    source: str
    blob_hash: str
    payload_hash: str

    @property
    def midpoint(self) -> float:
        """Point estimate, or the middle of a guidance range."""

        if self.value is not None:
            return self.value
        assert self.low is not None and self.high is not None
        return (self.low + self.high) / 2.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "entity_id": self.entity_id,
            "kind": self.kind,
            "metric": self.metric,
            "period": self.period,
            "value": self.value,
            "low": self.low,
            "high": self.high,
            "midpoint": self.midpoint,
            "published_at": self.published_at.isoformat(),
            "observed_at": self.observed_at.isoformat(),
            "source": self.source,
            "blob_hash": self.blob_hash,
            "payload_hash": self.payload_hash,
        }


def parse_snapshot(
    payload: Mapping[str, Any],
    *,
    observed_at: Optional[datetime] = None,
) -> list[ConsensusPoint]:
    """Validate one published consensus snapshot and derive content-addressed ids.

    A snapshot contains one or more points (estimate or guidance) for the same
    entity and publish time. Ids hash the normalized content, so re-importing
    the same snapshot is idempotent.
    """

    if not isinstance(payload, Mapping):
        raise ConsensusFormatError("top level must be an object")
    entity_id = _text(payload, "entity_id")
    source = _text(payload, "source")
    raw_published = payload.get("published_at")
    if not isinstance(raw_published, str):
        raise ConsensusFormatError("published_at must be an ISO timestamp")
    try:
        published_at = _aware(datetime.fromisoformat(raw_published), "published_at")
    except ValueError as exc:
        raise ConsensusFormatError(f"published_at is not ISO: {exc}") from exc

    observed = _aware(observed_at or utcnow(), "observed_at")
    raw_points = payload.get("points")
    if not isinstance(raw_points, list) or not raw_points:
        raise ConsensusFormatError("points must be a non-empty list")

    seen: set[str] = set()
    points: list[ConsensusPoint] = []
    for index, raw in enumerate(raw_points):
        if not isinstance(raw, Mapping):
            raise ConsensusFormatError(f"point {index} must be an object")
        kind = _text(raw, "kind")
        if kind not in KINDS:
            raise ConsensusFormatError(f"unknown kind: {kind}")
        metric = _text(raw, "metric")
        if metric not in METRICS:
            raise ConsensusFormatError(f"unknown metric: {metric}")
        period = _text(raw, "period")

        value: Optional[float] = None
        low: Optional[float] = None
        high: Optional[float] = None
        if kind == "estimate":
            value = _number(raw, "value")
        else:
            low = _number(raw, "low")
            high = _number(raw, "high")
            if low > high:
                raise ConsensusFormatError("guidance low must be <= high")

        content = {
            "entity_id": entity_id,
            "source": source,
            "published_at": published_at.isoformat(),
            "kind": kind,
            "metric": metric,
            "period": period,
            "value": value,
            "low": low,
            "high": high,
        }
        payload_hash = _sha256(_canonical(content))
        if payload_hash in seen:
            continue
        seen.add(payload_hash)
        points.append(
            ConsensusPoint(
                id=payload_hash,
                entity_id=entity_id,
                kind=kind,
                metric=metric,
                period=period,
                value=value,
                low=low,
                high=high,
                published_at=published_at,
                observed_at=observed,
                source=source,
                blob_hash=payload_hash,
                payload_hash=payload_hash,
            )
        )
    return points


class ConsensusStore:
    """Point-in-time consensus estimates and guidance."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def import_snapshot(
        self,
        payload: Mapping[str, Any],
        *,
        observed_at: Optional[datetime] = None,
    ) -> list[ConsensusPoint]:
        points = parse_snapshot(payload, observed_at=observed_at)
        with self.store.locked():
            self.store.connection.executemany(
                """
                INSERT INTO consensus_point
                (id, entity_id, kind, metric, period, value, low, high,
                 published_at, observed_at, source, blob_hash, payload_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                [
                    (
                        point.id,
                        point.entity_id,
                        point.kind,
                        point.metric,
                        point.period,
                        point.value,
                        point.low,
                        point.high,
                        point.published_at.isoformat(),
                        point.observed_at.isoformat(),
                        point.source,
                        point.blob_hash,
                        point.payload_hash,
                    )
                    for point in points
                ],
            )
            self.store.connection.commit()
        return points

