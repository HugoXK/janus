from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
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


class ConsensusNotFoundError(ConsensusError):
    """No consensus point exists for the entity at or before the requested as_of."""

    def __init__(
        self,
        entity_id: str,
        as_of: datetime,
        mode: str,
        filters: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.entity_id = entity_id
        self.as_of = as_of
        self.mode = mode
        self.filters = dict(filters or {})
        if self.filters:
            # Data exists, the filters excluded it: naming the clock would send
            # the reader to change --as-of instead of the filter.
            matching = " ".join(
                f"{name}={_visible(str(value))}"
                for name, value in sorted(self.filters.items())
            )
            super().__init__(
                f"no consensus for {entity_id} at {as_of.isoformat()} "
                f"matching {matching}: no such point at or before that time"
            )
            return
        clock = _clock_column(mode)
        super().__init__(
            f"no consensus for {entity_id}: no {clock} point at or before "
            f"{as_of.isoformat()}"
        )


class ConsensusHistoryError(ConsensusError):
    """A revision needs at least two points for the same key."""


class ConsensusAmbiguousError(ConsensusError):
    """A clock stamp that decides a read is shared by disagreeing points.

    Refusing is deliberate: when two snapshots disagree about the same key at
    the same instant, the answer is not "the larger hash". ``history()`` shows
    both points; ``latest()``, ``require()`` and ``revision()`` say so instead
    of rendering one of them as the truth. ``revision()`` refuses the same way
    when the stamp of the *previous* slot is contested, because that choice
    would also be arbitrary.
    """


@dataclass(frozen=True)
class Revision:
    """The last change between two consecutive points for one estimate key."""

    entity_id: str
    metric: str
    period: str
    kind: str
    direction: str
    previous: float
    current: float
    change: float
    change_pct: Optional[float]
    previous_id: str
    current_id: str
    as_of: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Surprise:
    """An actual result scored against the estimate that was current at ``as_of``."""

    entity_id: str
    metric: str
    period: str
    kind: str
    direction: str
    estimate: float
    actual: float
    surprise: float
    surprise_pct: Optional[float]
    point_id: str
    as_of: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _aware(value: datetime, name: str) -> datetime:
    """Return ``value`` in UTC, or refuse it by name.

    The type check comes first: ``None`` and strings reach this on the public
    read path (``as_of`` is caller input), and dereferencing ``.tzinfo`` on them
    raised ``AttributeError`` — an accident, not a contract. One message covers
    "not a datetime" and "naive", because both are the same argv mistake.
    """

    if not isinstance(value, datetime):
        raise ConsensusFormatError(f"{name} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ConsensusFormatError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


READ_MODES = {"published": "published_at", "observed": "observed_at"}


_PRINTABLE_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _visible(value: str) -> str:
    """Render a caller-supplied value on one line, without hiding it.

    Filter values reach an error string, so an unprintable character could forge
    a second line. Everything that is not printable becomes a visible escape —
    the common control characters get their textual form, anything else gets a
    hex or codepoint escape — rather than being stripped, because
    ``2025Q4<newline>foo`` and ``2025Q4foo`` are different values and the
    message exists to name the value that matched nothing.

    ``isprintable()`` rather than a comparison against codepoint 32: C1 NEL
    (U+0085) and the Unicode separators U+2028/U+2029 are line boundaries to
    ``str.splitlines()`` too, and escaping them keeps the one-line guarantee as
    wide as the test that asserts it.
    """

    rendered: list[str] = []
    for char in value:
        if char in _PRINTABLE_ESCAPES:
            rendered.append(_PRINTABLE_ESCAPES[char])
        elif char.isprintable():
            rendered.append(char)
        elif ord(char) <= 0xFF:
            rendered.append(f"\\x{ord(char):02x}")
        else:
            rendered.append(f"\\u{ord(char):04x}")
    return "".join(rendered)


def _sign(delta: float) -> int:
    """Classify a change as +1, -1 or 0 with the module's epsilon."""

    if delta > REVISION_EPSILON:
        return 1
    if delta < -REVISION_EPSILON:
        return -1
    return 0


def _format_change(value: float) -> str:
    """Render a change with a fixed precision and no trailing zeros.

    The message must be identical whichever order the tied points were imported
    in, and float subtraction leaves noise (``0.09999999999999987``) that would
    otherwise leak into the text.
    """

    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _clock_column(mode: str) -> str:
    """Map a read mode to the time column it filters on.

    ``published`` asks what the world could have known at ``as_of`` (the publish
    clock); ``observed`` asks what this system had actually ingested by then (the
    import clock). The two differ whenever a snapshot is imported after it was
    published, which is why the mode is explicit and published is the default.
    """

    try:
        return READ_MODES[mode]
    except KeyError:
        raise ValueError("mode must be 'published' or 'observed'") from None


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
        if self.low is None or self.high is None:
            raise ValueError(f"consensus point {self.id} has neither a value nor a range")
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

    def latest(
        self,
        entity_id: str,
        *,
        as_of: datetime,
        mode: str = "published",
        metric: Optional[str] = None,
        kind: Optional[str] = None,
        period: Optional[str] = None,
    ) -> list[ConsensusPoint]:
        """Latest point per (kind, metric, period) at or before ``as_of``.

        ``mode="published"`` filters on ``published_at``: what the world could
        have known. ``mode="observed"`` filters on ``observed_at``: what this
        system had actually ingested. A snapshot published before ``as_of`` but
        imported after it is returned by the first and excluded by the second.
        """

        column = _clock_column(mode)
        stamp = _aware(as_of, "as_of").isoformat()
        clauses = ["entity_id = ?", f"{column} <= ?"]
        params: list[object] = [entity_id, stamp]
        if metric is not None:
            clauses.append("metric = ?")
            params.append(metric)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if period is not None:
            clauses.append("period = ?")
            params.append(period)
        rows = self.store.connection.execute(
            f"""
            SELECT * FROM consensus_point
            WHERE {' AND '.join(clauses)}
            ORDER BY {column}, published_at, id
            """,  # noqa: S608  # column from _clock_column()'s closed whitelist; values are bound
            params,
        ).fetchall()
        grouped: dict[tuple[str, str, str], list[ConsensusPoint]] = {}
        for row in rows:
            point = self._row_to_point(row)
            grouped.setdefault((point.kind, point.metric, point.period), []).append(
                point
            )
        latest: dict[tuple[str, str, str], ConsensusPoint] = {}
        ties: list[str] = []
        for key in sorted(grouped, key=lambda item: (item[1], item[0], item[2])):
            points = grouped[key]
            # Only the stamp this read answers from can make the answer
            # ambiguous; a contradiction a later revision superseded is history,
            # not a reason to lock the key out of every later as_of.
            newest = getattr(points[-1], column).isoformat()
            bucket = [
                point for point in points if getattr(point, column).isoformat() == newest
            ]
            if len({point.id for point in bucket}) > 1:
                ties.append(
                    f"ambiguous {column}: {len(bucket)} points for "
                    f"{bucket[0].entity_id} {bucket[0].metric} {bucket[0].period} "
                    f"share {newest}"
                )
            else:
                latest[key] = points[-1]
        if ties:
            raise ConsensusAmbiguousError("\n".join(ties))
        return sorted(
            latest.values(), key=lambda point: (point.metric, point.kind, point.period)
        )

    def require(
        self,
        entity_id: str,
        *,
        as_of: datetime,
        mode: str = "published",
        metric: Optional[str] = None,
        kind: Optional[str] = None,
        period: Optional[str] = None,
    ) -> list[ConsensusPoint]:
        """``latest()`` that raises instead of returning an empty list."""

        points = self.latest(
            entity_id,
            as_of=as_of,
            mode=mode,
            metric=metric,
            kind=kind,
            period=period,
        )
        if not points:
            stamp = _aware(as_of, "as_of")
            filters = {
                name: value
                for name, value in (
                    ("metric", metric),
                    ("kind", kind),
                    ("period", period),
                )
                if value is not None
            }
            # Only call a read a filter miss when the same query without the
            # filters would have answered; otherwise the stamp is the reason.
            answered: list[ConsensusPoint] = []
            if filters:
                try:
                    answered = self.latest(entity_id, as_of=stamp, mode=mode)
                except ConsensusError:
                    # The filtered read is the question being answered. A
                    # diagnostic read that fails must not replace the empty-read
                    # answer with an error about a key the caller's filter
                    # excluded — the empty case raises what it always raised.
                    answered = []
            if answered:
                raise ConsensusNotFoundError(entity_id, stamp, mode, filters)
            raise ConsensusNotFoundError(entity_id, stamp, mode)
        return points

    def history(
        self,
        entity_id: str,
        *,
        as_of: datetime,
        metric: str,
        period: str,
        kind: str = "estimate",
        mode: str = "published",
    ) -> list[ConsensusPoint]:
        """Every point for one key at or before ``as_of``, oldest first.

        Order is the mode's clock, then ``published_at``, then id. A tie on the
        clock stamp returns **both** points: a list can show the contradiction
        that a single-value read refuses.
        """

        column = _clock_column(mode)
        stamp = _aware(as_of, "as_of").isoformat()
        rows = self.store.connection.execute(
            f"""
            SELECT * FROM consensus_point
            WHERE entity_id = ? AND metric = ? AND period = ? AND kind = ?
              AND {column} <= ?
            ORDER BY {column}, published_at, id
            """,  # noqa: S608  # column from _clock_column()'s closed whitelist; values are bound
            (entity_id, metric, period, kind, stamp),
        ).fetchall()
        return [self._row_to_point(row) for row in rows]

    @staticmethod
    def _row_to_point(row: Any) -> ConsensusPoint:
        return ConsensusPoint(
            id=str(row["id"]),
            entity_id=str(row["entity_id"]),
            kind=str(row["kind"]),
            metric=str(row["metric"]),
            period=str(row["period"]),
            value=row["value"],
            low=row["low"],
            high=row["high"],
            published_at=datetime.fromisoformat(row["published_at"]),
            observed_at=datetime.fromisoformat(row["observed_at"]),
            source=str(row["source"]),
            blob_hash=str(row["blob_hash"]),
            payload_hash=str(row["payload_hash"]),
        )


def revision(
    consensus: ConsensusStore,
    entity_id: str,
    *,
    as_of: datetime,
    metric: str,
    period: str,
    kind: str = "estimate",
    mode: str = "published",
) -> Revision:
    """Direction and size of the latest change for one estimate key.

    Reads through ``history()`` with the same ``as_of``/``mode`` contract as the
    rest of the module, so a revision never answers on a different clock than
    the history it is derived from.
    """

    points = consensus.history(
        entity_id, as_of=as_of, metric=metric, period=period, kind=kind, mode=mode
    )
    clock = _clock_column(mode)
    if len(points) >= 2 and getattr(points[-1], clock) == getattr(points[-2], clock):
        stamp = getattr(points[-1], clock).isoformat()
        raise ConsensusAmbiguousError(
            f"cannot compute a revision for {entity_id} {metric} {period}: "
            f"last two {clock} points share {stamp}"
        )
    if len(points) < 2:
        stamp = _aware(as_of, "as_of").isoformat()
        raise ConsensusHistoryError(
            f"need at least two {kind} points for {entity_id} {metric} {period}: "
            f"only {len(points)} {clock} point at or before {stamp}"
        )
    previous, current = points[-2], points[-1]
    # `history()` orders by the clock, then published_at, then id: id is a
    # display tie-break, not a decision rule. If another point in the window
    # shares the stamp `previous` answers from, the previous value was being
    # chosen by that tie-break — refuse instead, and say how large the
    # ambiguity is.
    previous_stamp = getattr(previous, clock)
    contested = [
        point for point in points if getattr(point, clock) == previous_stamp
    ]
    if len(contested) > 1:
        changes = sorted(current.midpoint - point.midpoint for point in contested)
        rendered = ", ".join(_format_change(change) for change in changes)
        raise ConsensusAmbiguousError(
            f"cannot compute a revision for {entity_id} {metric} {period}: "
            f"{len(contested)} points share {previous_stamp.isoformat()} as the "
            f"previous {clock} stamp, so the previous value is ambiguous "
            f"(candidate changes: {rendered})"
        )
    change = current.midpoint - previous.midpoint
    direction = {1: "up", -1: "down", 0: "flat"}[_sign(change)]
    change_pct = (
        100.0 * change / abs(previous.midpoint) if previous.midpoint != 0 else None
    )
    return Revision(
        entity_id=entity_id,
        metric=metric,
        period=period,
        kind=kind,
        direction=direction,
        previous=previous.midpoint,
        current=current.midpoint,
        change=change,
        change_pct=change_pct,
        previous_id=previous.id,
        current_id=current.id,
        as_of=_aware(as_of, "as_of").isoformat(),
    )


def surprise(
    consensus: ConsensusStore,
    entity_id: str,
    *,
    as_of: datetime,
    metric: str,
    period: str,
    actual: float,
    kind: str = "estimate",
    mode: str = "published",
) -> Surprise:
    """Compare an actual result with the latest consensus estimate at ``as_of``."""

    if not math.isfinite(actual):
        raise ConsensusFormatError("actual must be a finite number")
    points = consensus.latest(
        entity_id, as_of=as_of, mode=mode, metric=metric, kind=kind, period=period
    )
    if len(points) != 1:
        raise ConsensusNotFoundError(entity_id, _aware(as_of, "as_of"), mode)
    point = points[0]
    estimate = point.midpoint
    delta = actual - estimate
    direction = {1: "beat", -1: "miss", 0: "inline"}[_sign(delta)]
    pct = 100.0 * delta / abs(estimate) if estimate != 0 else None
    return Surprise(
        entity_id=entity_id,
        metric=metric,
        period=period,
        kind=kind,
        direction=direction,
        estimate=estimate,
        actual=actual,
        surprise=delta,
        surprise_pct=pct,
        point_id=point.id,
        as_of=_aware(as_of, "as_of").isoformat(),
    )
