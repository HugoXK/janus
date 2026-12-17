"""Turn stored observations into the feature vectors the console reads.

Ingestion writes ``Observation`` rows. The dashboards read one materialised
vector per ``panel:market``, ``panel:sector`` and per entity. Without this
module those two halves never meet: an operator can ingest a year of prices and
the console still answers ``not_materialized``.

Every frame is built through ``query_observations_as_of``, so it contains only
rows the world could have known at ``as_of``. A later restatement therefore
cannot leak into an earlier vector, and materialising the same instant twice is
byte-identical because the source digest is taken over the visible rows alone.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

import pandas as pd

from ..markets import resolve_market
from ..memory.models import ObservationKind
from ..memory.store import JanusStore
from .bars import require_daily_bar
from .breadth import percent_above_ma
from .feature_store import FeatureStore
from .features import compute_features
from .regime import latest_regime
from .sector import sector_snapshot

#: Feature-store entities that carry the dashboard inputs. They live here, next
#: to the builders, so the write side and ``mcp.service`` cannot drift apart.
MARKET_PANEL_ENTITY = "panel:market"
SECTOR_PANEL_ENTITY = "panel:sector"

DEFAULT_BENCHMARK = "SPY"

#: The SPDR sector ETFs, in GICS order. A symbol maps to the display name the
#: rotation map uses; an operator can replace any pair with ``--sector``.
SECTOR_ETFS: tuple[tuple[str, str], ...] = (
    ("XLK", "Technology"),
    ("XLF", "Financials"),
    ("XLV", "Health Care"),
    ("XLY", "Consumer Discretionary"),
    ("XLI", "Industrials"),
    ("XLP", "Consumer Staples"),
    ("XLE", "Energy"),
    ("XLU", "Utilities"),
    ("XLB", "Materials"),
    ("XLRE", "Real Estate"),
    ("XLC", "Communication Services"),
)

#: A 200-day moving average and the 200-day trend need 200 closes before the
#: regime label means anything. Fewer rows is a refusal, never an ``unknown``
#: label that silently renders.
MIN_MARKET_OBSERVATIONS = 200

#: 63-day relative returns plus a 21-day momentum shift need 84 observations
#: before the quadrant is defined (the RRG window).
MIN_SECTOR_OBSERVATIONS = 84

_PRICE_COLUMNS = ("open", "high", "low", "close", "volume")


def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def price_frame(store: JanusStore, entity_id: str, as_of: datetime) -> pd.DataFrame:
    """The visible daily price rows for ``entity_id``, indexed by UTC date.

    Rows with no usable close are skipped. When two sources publish the same
    trading date, the later ``published_at`` wins; the query's stable order
    makes that deterministic for a fixed store. A row that names a non-daily
    interval is refused with :class:`~janus.analysis.bars.IntradayGrainError`
    rather than collapsed into the day, because a daily frame over minute bars
    would silently keep one bar of the day.
    """

    observations = store.query_observations_as_of(
        entity_id, as_of, kind=ObservationKind.price
    )
    records: dict[pd.Timestamp, dict[str, float]] = {}
    for observation in observations:
        value = observation.value or {}
        require_daily_bar(
            value, entity_id=entity_id, source=observation.source
        )
        close = _number(value.get("close"))
        if close is None:
            continue
        stamp = pd.Timestamp(observation.published_at)
        if stamp.tzinfo is not None:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        record: dict[str, float] = {"close": close}
        for name in ("open", "high", "low", "volume"):
            number = _number(value.get(name))
            if number is not None:
                record[name] = number
        records[stamp.normalize()] = record
    if not records:
        return pd.DataFrame(columns=list(_PRICE_COLUMNS))
    frame = pd.DataFrame.from_dict(records, orient="index").sort_index()
    return frame.reindex(columns=[name for name in _PRICE_COLUMNS if name in frame])


def _require_history(
    frame: pd.DataFrame, label: str, as_of: datetime, minimum: int
) -> None:
    if len(frame) >= minimum:
        return
    raise ValueError(
        f"{label} has {len(frame)} visible price observation(s) at or before "
        f"{as_of.isoformat()}; need at least {minimum} to materialise this vector"
    )


@dataclass(frozen=True)
class FeatureBuild:
    """A computed vector plus the input frames its source digest covers."""

    features: dict[str, Any]
    inputs: Mapping[str, pd.DataFrame]

    def source_hash(self) -> str:
        """A deterministic digest of the visible rows, not of the clock."""

        payload: dict[str, list[list[Any]]] = {}
        for name in sorted(self.inputs):
            rows: list[list[Any]] = []
            for stamp, row in self.inputs[name].iterrows():
                values: dict[str, float] = {}
                for field in _PRICE_COLUMNS:
                    number = _number(row.get(field))
                    if number is not None:
                        values[field] = number
                if "close" not in values:
                    continue
                rows.append([stamp.strftime("%Y-%m-%d"), values])
            payload[name] = rows
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_stock(
    store: JanusStore,
    entity_id: str,
    as_of: datetime,
    *,
    benchmark: Optional[str],
) -> FeatureBuild:
    frame = price_frame(store, entity_id, as_of)
    if frame.empty:
        raise ValueError(
            f"no visible price observations for {entity_id} at or before "
            f"{as_of.isoformat()}"
        )
    inputs: dict[str, pd.DataFrame] = {entity_id: frame}
    bench = None
    if benchmark and benchmark != entity_id:
        bench_frame = price_frame(store, benchmark, as_of)
        if bench_frame.empty:
            raise ValueError(
                f"benchmark {benchmark!r} has no visible price observation at or "
                f"before {as_of.isoformat()}"
            )
        bench = bench_frame["close"]
        inputs[benchmark] = bench_frame
    features = compute_features(
        frame, benchmark=bench, as_of=as_of, entity_id=entity_id
    )
    return FeatureBuild(features=features, inputs=inputs)


def _pairs(
    values: Optional[Sequence[tuple[str, str]]], default: Sequence[tuple[str, str]]
) -> tuple[tuple[str, str], ...]:
    if not values:
        return tuple(default)
    seen: set[str] = set()
    seen_labels: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for symbol, label in values:
        if symbol in seen:
            raise ValueError(f"duplicate symbol {symbol!r}")
        if label in seen_labels:
            raise ValueError(f"duplicate label {label!r}")
        seen.add(symbol)
        seen_labels.add(label)
        pairs.append((symbol, label))
    return tuple(pairs)


def build_market_features(
    store: JanusStore,
    as_of: datetime,
    *,
    benchmark: Optional[str] = None,
    universe: Optional[Sequence[str]] = None,
    indices: Optional[Sequence[tuple[str, str]]] = None,
    market: str = "XNYS",
) -> FeatureBuild:
    """A market vector: regime label, breadth, volatility and index levels.

    ``breadth`` is measured over the symbols the operator names, so a one-name
    universe is truthfully 0% or 100%, not a fabricated cross-section. Index
    levels are each symbol's last visible close; they are levels of *that*
    symbol, which is why the label is explicit rather than inferred. ``market``
    is normalized through :func:`janus.markets.resolve_market` and stored as the
    MIC; an unknown value is refused naming the input, the known codes and the
    ``as_of`` date.
    """

    try:
        resolved = resolve_market(market)
    except ValueError as exc:
        raise ValueError(f"{exc}; as_of {as_of.date().isoformat()}") from exc
    bench_symbol = benchmark or DEFAULT_BENCHMARK
    bench_frame = price_frame(store, bench_symbol, as_of)
    _require_history(bench_frame, f"benchmark {bench_symbol!r}", as_of, MIN_MARKET_OBSERVATIONS)

    symbols: list[str] = []
    for symbol in [bench_symbol, *(universe or [])]:
        if symbol not in symbols:
            symbols.append(symbol)
    inputs: dict[str, pd.DataFrame] = {bench_symbol: bench_frame}
    closes: dict[str, pd.Series] = {bench_symbol: bench_frame["close"]}
    for symbol in symbols:
        if symbol in inputs:
            continue
        frame = price_frame(store, symbol, as_of)
        _require_history(
            frame, f"breadth symbol {symbol!r}", as_of, MIN_MARKET_OBSERVATIONS
        )
        inputs[symbol] = frame
        closes[symbol] = frame["close"]

    breadth = percent_above_ma(pd.DataFrame(closes), 200).dropna()
    if breadth.empty:
        raise ValueError(
            f"breadth is undefined at {as_of.isoformat()}: the supplied universe "
            f"has no shared 200-day history"
        )
    breadth_now = _number(breadth.iloc[-1])
    if breadth_now is None:
        raise ValueError(f"breadth is not finite at {as_of.isoformat()}")
    latest = latest_regime(bench_frame["close"], breadth)
    regime = str(latest["regime"])
    if regime == "unknown":
        raise ValueError(
            f"regime is unknown at {as_of.isoformat()}; the benchmark needs a "
            "longer or less gappy price history"
        )
    realized = _number(latest["volatility"])
    if realized is None:
        raise ValueError(f"volatility is undefined at {as_of.isoformat()}")
    volatility: dict[str, float] = {"realized": round(realized, 6)}
    percentile = _number(latest["volatility_percentile"])
    if percentile is not None:
        volatility["percentile"] = round(percentile, 6)

    pairs = _pairs(indices, ())
    levels: dict[str, float] = {}
    selected: list[tuple[str, str]] = [(bench_symbol, bench_symbol)]
    for symbol, label in pairs:
        if symbol not in {item[0] for item in selected}:
            selected.append((symbol, label))
    for symbol, label in selected:
        frame = inputs.get(symbol)
        if frame is None:
            frame = price_frame(store, symbol, as_of)
        if frame.empty:
            raise ValueError(
                f"index {symbol!r} has no visible price observation at or before "
                f"{as_of.isoformat()}"
            )
        inputs.setdefault(symbol, frame)
        close = _number(frame["close"].iloc[-1])
        if close is None:
            raise ValueError(f"index {symbol!r} has no usable close")
        levels[label] = round(close, 6)

    features: dict[str, Any] = {
        "market": resolved.mic,
        "regime": regime,
        "breadth": {"percent_above_ma": round(breadth_now, 6)},
        "volatility": volatility,
        "indices": levels,
    }
    return FeatureBuild(features=features, inputs=inputs)


def build_sector_features(
    store: JanusStore,
    as_of: datetime,
    *,
    benchmark: Optional[str] = None,
    sectors: Optional[Sequence[tuple[str, str]]] = None,
) -> FeatureBuild:
    """One rotation row per supplied sector, or a refusal naming what is missing.

    A sector whose history is too short is not rendered as a zeroed row: the
    contract calls that a missing dashboard, so the build fails and names the
    symbol instead.
    """

    bench_symbol = benchmark or DEFAULT_BENCHMARK
    bench_frame = price_frame(store, bench_symbol, as_of)
    _require_history(
        bench_frame, f"benchmark {bench_symbol!r}", as_of, MIN_SECTOR_OBSERVATIONS
    )

    pairs = _pairs(sectors, SECTOR_ETFS)
    inputs: dict[str, pd.DataFrame] = {bench_symbol: bench_frame}
    columns: dict[str, pd.Series] = {}
    missing: list[str] = []
    for symbol, label in pairs:
        frame = price_frame(store, symbol, as_of)
        if len(frame) < MIN_SECTOR_OBSERVATIONS:
            missing.append(f"{symbol} ({len(frame)} rows)")
            continue
        inputs[symbol] = frame
        columns[label] = frame["close"]
    if missing:
        raise ValueError(
            "sector vector needs at least "
            f"{MIN_SECTOR_OBSERVATIONS} visible closes per symbol; missing: "
            + ", ".join(missing)
        )

    snapshot = sector_snapshot(pd.DataFrame(columns), bench_frame["close"], window=63)
    rows: list[dict[str, Any]] = []
    for name, row in snapshot.iterrows():
        values: dict[str, Any] = {"sector": str(name)}
        for field in (
            "relative_return_63d",
            "rs_ratio",
            "rs_momentum",
            "quadrant",
            "breadth",
        ):
            if field == "quadrant":
                values[field] = str(row.get(field, "neutral"))
                continue
            number = _number(row.get(field))
            if number is None:
                raise ValueError(
                    f"sector {name!r} field {field!r} is not finite at "
                    f"{as_of.isoformat()}"
                )
            values[field] = round(number, 6)
        rows.append(values)

    features: dict[str, Any] = {
        "benchmark": bench_symbol,
        "sectors": rows,
    }
    return FeatureBuild(features=features, inputs=inputs)


def build_features(
    store: JanusStore,
    entity_id: str,
    as_of: datetime,
    *,
    benchmark: Optional[str] = None,
    universe: Optional[Sequence[str]] = None,
    indices: Optional[Sequence[tuple[str, str]]] = None,
    sectors: Optional[Sequence[tuple[str, str]]] = None,
    market: str = "XNYS",
) -> FeatureBuild:
    """Dispatch on the entity id: two panel ids, everything else is a stock."""

    if entity_id == MARKET_PANEL_ENTITY:
        return build_market_features(
            store, as_of, benchmark=benchmark, universe=universe, indices=indices,
            market=market,
        )
    if market != "XNYS":
        raise ValueError(
            f"market {market!r} is only valid for {MARKET_PANEL_ENTITY}, "
            f"not entity {entity_id!r}"
        )
    if entity_id == SECTOR_PANEL_ENTITY:
        return build_sector_features(store, as_of, benchmark=benchmark, sectors=sectors)
    return _build_stock(store, entity_id, as_of, benchmark=benchmark)


def materialize_build(
    feature_store: FeatureStore,
    entity_id: str,
    as_of: datetime,
    build: FeatureBuild,
    *,
    version: str = "v1",
    allow_revision: bool = False,
) -> str:
    """Store a computed build and return its ``features_hash``."""

    return feature_store.materialize(
        entity_id,
        as_of,
        build.features,
        version=version,
        source_hash=build.source_hash(),
        allow_revision=allow_revision,
    )
