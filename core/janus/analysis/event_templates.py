"""Empirical event impact templates: forward returns by type, regime, surprise.

Events are explicit input; nothing here classifies news. A template is built
only from data at or before ``as_of`` and refuses to answer from a thin cell.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence

import pandas as pd

from .regime import classify_regime, regime_features

EVENT_TYPES = ("earnings", "guidance", "ma", "litigation", "insider")
SURPRISE_BUCKETS = ("negative", "in-line", "positive")
EVENT_COLUMNS = (
    "event_id",
    "entity_id",
    "event_type",
    "event_date",
    "resolved_at",
    "surprise_pct",
)
DEFAULT_WINDOWS = (1, 5)
DEFAULT_MIN_N = 5
DEFAULT_SURPRISE_THRESHOLD_PCT = 2.5
QUANTILES = (0.10, 0.25, 0.50, 0.75, 0.90)
TEMPLATE_VERSION = "v1"
STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient_sample"


class EventTemplateInputError(ValueError):
    """Invalid input the caller must fix (CLI exit 2)."""


class EventTemplateDataError(ValueError):
    """Insufficient or unusable data (CLI exit 3)."""


class TemplateNotFound(EventTemplateDataError):
    """The requested (event_type, regime, bucket) cell does not exist."""


class TemplateInsufficient(EventTemplateDataError):
    """The cell exists but holds fewer than ``min_n`` observations."""

    def __init__(self, message: str, *, n: int, min_n: int) -> None:
        super().__init__(message)
        self.n = n
        self.min_n = min_n


@dataclass(frozen=True)
class EventRow:
    event_id: str
    entity_id: str
    event_type: str
    event_date: datetime
    resolved_at: datetime
    surprise_pct: float


@dataclass(frozen=True)
class TemplateCell:
    event_type: str
    regime: str
    surprise_bucket: str
    window: int
    n: int
    mean: float
    stdev: Optional[float]
    quantiles: dict[str, float]
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "regime": self.regime,
            "surprise_bucket": self.surprise_bucket,
            "window": self.window,
            "n": self.n,
            "mean": _round(self.mean),
            "stdev": None if self.stdev is None else _round(self.stdev),
            "quantiles": {key: _round(value) for key, value in self.quantiles.items()},
            "status": self.status,
        }


@dataclass(frozen=True)
class TemplateSet:
    as_of: datetime
    windows: tuple[int, ...]
    min_n: int
    surprise_threshold_pct: float
    benchmark: Optional[str]
    provenance: dict[str, Any]
    cells: tuple[TemplateCell, ...]
    after_as_of: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "template_version": TEMPLATE_VERSION,
            "as_of": self.as_of.isoformat(),
            "windows": list(self.windows),
            "min_n": self.min_n,
            "surprise_threshold_pct": _round(self.surprise_threshold_pct),
            "benchmark": self.benchmark,
            "provenance": self.provenance,
            "cells": [cell.to_dict() for cell in self.cells],
        }
        payload["template_hash"] = _hash_payload(payload)
        return payload


@dataclass(frozen=True)
class ImpactWindow:
    window: int
    n: int
    mean: float
    status: str
    quantiles: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.window,
            "n": self.n,
            "mean": _round(self.mean),
            "status": self.status,
            "quantiles": {key: _round(value) for key, value in self.quantiles.items()},
        }


@dataclass(frozen=True)
class TemplateImpact:
    event_type: str
    regime: str
    surprise_bucket: str
    template_hash: str
    windows: tuple[ImpactWindow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "regime": self.regime,
            "surprise_bucket": self.surprise_bucket,
            "template_hash": self.template_hash,
            "windows": [window.to_dict() for window in self.windows],
        }


def load_events_csv(path: Any) -> tuple[EventRow, ...]:
    """Read the explicit event table; every bad row is named by its line number."""

    try:
        frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise EventTemplateInputError(f"invalid input — cannot read {path}: {exc}") from exc
    missing = [column for column in EVENT_COLUMNS if column not in frame.columns]
    if missing:
        raise EventTemplateInputError(
            "invalid input — missing column(s): " + ", ".join(missing)
        )
    if frame.empty:
        raise EventTemplateInputError("invalid input — event table has no rows")

    rows: list[EventRow] = []
    seen: set[str] = set()
    for offset, record in enumerate(frame.to_dict("records")):
        line = offset + 2  # header is line 1
        event_id = str(record["event_id"]).strip()
        entity_id = str(record["entity_id"]).strip()
        if not event_id:
            raise EventTemplateInputError(f"line {line}: event_id is empty")
        if not entity_id:
            raise EventTemplateInputError(f"line {line}: entity_id is empty")
        if event_id in seen:
            raise EventTemplateInputError(f"line {line}: duplicate event_id {event_id!r}")
        seen.add(event_id)
        event_type = str(record["event_type"]).strip()
        if event_type not in EVENT_TYPES:
            raise EventTemplateInputError(
                f"line {line}: unknown event_type {event_type!r}; "
                f"expected one of {', '.join(EVENT_TYPES)}"
            )
        event_date = _parse_stamp(record["event_date"], line, "event_date", kind="date")
        resolved_at = _parse_stamp(record["resolved_at"], line, "resolved_at")
        if resolved_at < event_date:
            raise EventTemplateInputError(
                f"line {line}: resolved_at {resolved_at.isoformat()} is before "
                f"event_date {event_date.date().isoformat()}"
            )
        surprise_pct = _parse_float(record["surprise_pct"], line, "surprise_pct")
        rows.append(
            EventRow(
                event_id=event_id,
                entity_id=entity_id,
                event_type=event_type,
                event_date=event_date,
                resolved_at=resolved_at,
                surprise_pct=surprise_pct,
            )
        )
    return tuple(sorted(rows, key=lambda row: row.event_id))


def build_templates(
    events: Sequence[EventRow],
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    windows: Sequence[int] = DEFAULT_WINDOWS,
    min_n: int = DEFAULT_MIN_N,
    benchmark: Optional[str] = None,
    breadth: Optional[pd.Series] = None,
    surprise_threshold_pct: float = DEFAULT_SURPRISE_THRESHOLD_PCT,
) -> TemplateSet:
    """Bucket forward returns by event type, regime, and surprise.

    Only ``resolved_at <= as_of`` events and bars ``<= as_of`` are used. An event
    is excluded as a whole when any requested window lacks a price.
    """

    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise EventTemplateInputError("as_of must be timezone-aware")
    ordered_windows = tuple(int(window) for window in windows)
    if not ordered_windows or any(window < 1 for window in ordered_windows):
        raise EventTemplateInputError("invalid input — windows must be positive sessions")
    if min_n < 1:
        raise EventTemplateInputError("invalid input — min_n must be at least 1")
    if not math.isfinite(surprise_threshold_pct) or surprise_threshold_pct < 0:
        raise EventTemplateInputError("invalid input — surprise threshold must be finite")

    stamp = pd.Timestamp(as_of).tz_convert("UTC").tz_localize(None)
    panel = _panel_until(prices, stamp)
    if benchmark is not None and benchmark not in panel.columns:
        raise EventTemplateInputError(
            f"invalid input — benchmark {benchmark!r} is not in the price panel"
        )

    excluded = {"missing_forward_price": 0, "unknown_regime": 0}
    samples: dict[tuple[str, str, str, int], list[float]] = {}
    sorted_events = sorted(events, key=lambda row: row.event_id)
    admitted = [event for event in sorted_events if event.resolved_at <= as_of]
    for event in admitted:
        if event.entity_id not in panel.columns:
            excluded["missing_forward_price"] += 1
            continue
        session = pd.Timestamp(event.event_date).tz_convert("UTC").tz_localize(None)
        positions = panel.index.get_indexer([session])
        if positions[0] < 0:
            excluded["missing_forward_price"] += 1
            continue
        position = int(positions[0])
        regime = _event_regime(panel[event.entity_id], position, breadth)
        if regime == "unknown":
            excluded["unknown_regime"] += 1
            continue
        bucket = _surprise_bucket(event.surprise_pct, surprise_threshold_pct)
        returns: dict[int, float] = {}
        for window in ordered_windows:
            value = _forward_return(panel, event.entity_id, position, window, benchmark)
            if value is None:
                break
            returns[window] = value
        if len(returns) != len(ordered_windows):
            excluded["missing_forward_price"] += 1
            continue
        for window, value in returns.items():
            samples.setdefault((event.event_type, regime, bucket, window), []).append(value)

    cells: list[TemplateCell] = []
    for key in sorted(samples):
        values = sorted(samples[key])
        event_type, regime, bucket, window = key
        cells.append(
            TemplateCell(
                event_type=event_type,
                regime=regime,
                surprise_bucket=bucket,
                window=window,
                n=len(values),
                mean=sum(values) / len(values),
                stdev=_stdev(values),
                quantiles=_quantiles(values),
                status=STATUS_OK if len(values) >= min_n else STATUS_INSUFFICIENT,
            )
        )

    provenance = {
        "events_sha256": _events_digest(admitted),
        "prices_sha256": _prices_digest(panel),
        "events": len(admitted),
        "excluded": excluded,
        "breadth": "default=0.5" if breadth is None else "supplied",
        "forward_price": "close(event_date) to close(event_date + N sessions)",
    }
    return TemplateSet(
        as_of=as_of,
        windows=ordered_windows,
        min_n=min_n,
        surprise_threshold_pct=surprise_threshold_pct,
        benchmark=benchmark,
        provenance=provenance,
        cells=tuple(cells),
        after_as_of=len(sorted_events) - len(admitted),
    )


def apply_template(
    template: TemplateSet,
    *,
    event_type: str,
    regime: str,
    surprise_pct: float,
) -> TemplateImpact:
    """Look up one cell; a missing or thin cell is an error, never a zero."""

    if event_type not in EVENT_TYPES:
        raise EventTemplateInputError(
            f"invalid input — unknown event_type {event_type!r}; "
            f"expected one of {', '.join(EVENT_TYPES)}"
        )
    bucket = _surprise_bucket(surprise_pct, template.surprise_threshold_pct)
    matched = [
        cell
        for cell in template.cells
        if cell.event_type == event_type
        and cell.regime == regime
        and cell.surprise_bucket == bucket
    ]
    if not matched:
        raise TemplateNotFound(
            f"no template cell for event_type={event_type} regime={regime} "
            f"surprise_bucket={bucket} in template {template.to_dict()['template_hash'][:16]}"
        )
    thin = [cell for cell in matched if cell.status == STATUS_INSUFFICIENT]
    if thin:
        cell = min(thin, key=lambda item: (item.n, item.window))
        raise TemplateInsufficient(
            f"cell event_type={event_type} regime={regime} surprise_bucket={bucket} "
            f"window={cell.window} has n={cell.n} < min_n={template.min_n}; "
            "no estimate is returned",
            n=cell.n,
            min_n=template.min_n,
        )
    matched.sort(key=lambda cell: cell.window)
    return TemplateImpact(
        event_type=event_type,
        regime=regime,
        surprise_bucket=bucket,
        template_hash=template.to_dict()["template_hash"],
        windows=tuple(
            ImpactWindow(
                window=cell.window,
                n=cell.n,
                mean=cell.mean,
                status=cell.status,
                quantiles=cell.quantiles,
            )
            for cell in matched
        ),
    )


def load_template(path: Any) -> TemplateSet:
    """Read a template file and refuse one whose digest no longer matches."""

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EventTemplateDataError(f"invalid template — cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict) or "cells" not in raw:
        raise EventTemplateDataError(f"invalid template — {path} is not a template document")
    stored = raw.get("template_hash")
    payload = {key: value for key, value in raw.items() if key != "template_hash"}
    if not isinstance(stored, str) or _hash_payload(payload) != stored:
        raise EventTemplateDataError(
            f"template digest mismatch — {path} does not hash to its recorded template_hash"
        )
    try:
        as_of = datetime.fromisoformat(str(raw["as_of"]))
        cells = tuple(
            TemplateCell(
                event_type=str(cell["event_type"]),
                regime=str(cell["regime"]),
                surprise_bucket=str(cell["surprise_bucket"]),
                window=int(cell["window"]),
                n=int(cell["n"]),
                mean=float(cell["mean"]),
                stdev=None if cell["stdev"] is None else float(cell["stdev"]),
                quantiles={key: float(value) for key, value in cell["quantiles"].items()},
                status=str(cell["status"]),
            )
            for cell in raw["cells"]
        )
        template = TemplateSet(
            as_of=as_of,
            windows=tuple(int(window) for window in raw["windows"]),
            min_n=int(raw["min_n"]),
            surprise_threshold_pct=float(raw["surprise_threshold_pct"]),
            benchmark=raw.get("benchmark"),
            provenance=dict(raw["provenance"]),
            cells=cells,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise EventTemplateDataError(f"invalid template — {path}: {exc}") from exc
    return template


def _parse_stamp(value: str, line: int, column: str, *, kind: str = "timestamp") -> datetime:
    try:
        stamp = pd.Timestamp(str(value).strip()).to_pydatetime()
    except (TypeError, ValueError) as exc:
        raise EventTemplateInputError(
            f"line {line}: {column} {value!r} is not a timestamp"
        ) from exc
    if kind == "date":
        stamp = stamp.replace(hour=0, minute=0, second=0, microsecond=0)
        stamp = stamp.replace(tzinfo=stamp.tzinfo or _utc())
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise EventTemplateInputError(
            f"line {line}: {column} {value!r} has no timezone; write an explicit offset"
        )
    return stamp.astimezone(_utc())


def _utc():
    from datetime import timezone

    return timezone.utc


def _parse_float(value: str, line: int, column: str) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise EventTemplateInputError(f"line {line}: {column} {value!r} is not a number") from exc
    if not math.isfinite(number):
        raise EventTemplateInputError(f"line {line}: {column} {value!r} is not finite")
    return number


def _panel_until(prices: pd.DataFrame, stamp: pd.Timestamp) -> pd.DataFrame:
    frame = prices.copy()
    index = pd.DatetimeIndex(frame.index)
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    frame.index = index
    frame = frame.sort_index()
    frame = frame.loc[frame.index <= stamp]
    numeric = frame.apply(pd.to_numeric, errors="coerce")
    return numeric.sort_index(axis=1)


def _event_regime(
    close: pd.Series, position: int, breadth: Optional[pd.Series]
) -> str:
    history = close.iloc[:position].dropna()
    if len(history) < 2:
        return "unknown"
    series = pd.Series(history.to_numpy(), index=pd.DatetimeIndex(history.index))
    breadth_series = None if breadth is None else breadth
    frame = regime_features(series, breadth_series)
    if frame.empty:
        return "unknown"
    row = frame.iloc[-1]
    return classify_regime(
        volatility=float(row["volatility"]),
        trend=float(row["trend"]),
        breadth=float(row["breadth"]),
    )


def _forward_return(
    panel: pd.DataFrame,
    symbol: str,
    position: int,
    window: int,
    benchmark: Optional[str],
) -> Optional[float]:
    end = position + window
    if end >= len(panel):
        return None
    start_price = panel[symbol].iloc[position]
    end_price = panel[symbol].iloc[end]
    if not (math.isfinite(start_price) and math.isfinite(end_price)) or start_price == 0:
        return None
    value = float(end_price / start_price - 1.0)
    if benchmark is not None:
        bench_start = panel[benchmark].iloc[position]
        bench_end = panel[benchmark].iloc[end]
        if not (math.isfinite(bench_start) and math.isfinite(bench_end)) or bench_start == 0:
            return None
        value -= float(bench_end / bench_start - 1.0)
    return value


def _surprise_bucket(surprise_pct: float, threshold: float) -> str:
    if not math.isfinite(surprise_pct):
        raise EventTemplateInputError("invalid input — surprise_pct must be finite")
    if surprise_pct <= -threshold:
        return "negative"
    if surprise_pct >= threshold:
        return "positive"
    return "in-line"


def _stdev(values: Sequence[float]) -> Optional[float]:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(variance)


def _quantiles(values: Sequence[float]) -> dict[str, float]:
    """Linear interpolation at ``index = (n - 1) * q`` on the sorted sample."""

    ordered = sorted(values)
    last = len(ordered) - 1
    quantiles: dict[str, float] = {}
    for q in QUANTILES:
        index = last * q
        low = math.floor(index)
        high = min(low + 1, last)
        weight = index - low
        quantiles[f"p{int(round(q * 100))}"] = ordered[low] + (ordered[high] - ordered[low]) * weight
    return quantiles


def _events_digest(events: Sequence[EventRow]) -> str:
    payload = [
        [
            event.event_id,
            event.entity_id,
            event.event_type,
            event.event_date.date().isoformat(),
            event.resolved_at.isoformat(),
            _round(event.surprise_pct),
        ]
        for event in events
    ]
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _prices_digest(panel: pd.DataFrame) -> str:
    payload = [
        [
            stamp.date().isoformat(),
            symbol,
            _round(float(panel.at[stamp, symbol]))
            if math.isfinite(float(panel.at[stamp, symbol]))
            else None,
        ]
        for stamp in panel.index
        for symbol in sorted(panel.columns)
    ]
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _hash_payload(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _round(value: float) -> float:
    return round(float(value), 10)
