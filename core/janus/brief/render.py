"""The four-section daily brief: regime, breadth, watchlist changes, thesis alerts.

A pure read over the store: same store and same ``as_of`` give byte-identical
output, so no wall clock enters the payload. The header records the ``as_of``
instead of a render timestamp, because a timestamp would make two runs differ.
Every fact carries its stored source id and the ``as_of`` it was read at; a
section with no usable data prints one explicit ``insufficient data — ...`` line.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

import pandas as pd

from ..analysis.regime import classify_regime, realized_volatility, trend_strength
from ..memory.models import ObservationKind, Prediction, Thesis, ThesisStatus
from ..memory.store import JanusStore

SECTIONS = ("regime", "breadth", "watchlist changes", "thesis alerts")
TREND_WINDOW = 200
VOLATILITY_WINDOW = 20
CHANGE_DAYS = 7
INSUFFICIENT = "insufficient data — "
ALERT_STATUSES = (ThesisStatus.active, ThesisStatus.strengthened, ThesisStatus.weakened)


class BriefRangeError(ValueError):
    """``as_of`` predates everything the store can answer for."""


def _stamp(as_of: datetime) -> str:
    return as_of.astimezone(timezone.utc).isoformat()


def _num(value: float, places: int = 2) -> str:
    return f"{value:.{places}f}"


def _fact(
    text: str,
    source: str | None,
    as_of: str,
    values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fact: dict[str, Any] = {"text": text, "source": source, "as_of": as_of}
    if values is not None:
        fact["values"] = values
    return fact


def _insufficient(
    what: str,
    as_of: str,
    *,
    subject: str,
    reason: str,
    **params: Any,
) -> dict[str, Any]:
    """An empty section, with the shape a UI needs to say why in its own words.

    ``text`` stays the CLI contract. ``values`` names the section, a stable
    reason code and the factual parameters behind it; a reader that does not
    know the code falls back to the text.
    """

    values = {"kind": "insufficient", "subject": subject, "reason": reason}
    values.update(params)
    return _fact(f"{INSUFFICIENT}{what}", None, as_of, values)


def _price_points(
    store: JanusStore, entity_id: str, as_of: datetime
) -> list[tuple[datetime, float, str]]:
    """Ordered ``(stamp, close, observation id)``; the last row per stamp wins."""

    points: dict[datetime, tuple[float, str]] = {}
    for row in store.query_observations_as_of(entity_id, as_of, ObservationKind.price):
        try:
            close = float(row.value["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(close):
            points[row.published_at] = (close, row.id)
    return [(stamp, *points[stamp]) for stamp in sorted(points)]


def _series(points: Sequence[tuple[datetime, float, str]]) -> pd.Series:
    if not points:
        return pd.Series(dtype=float)
    return pd.Series(
        [close for _, close, _ in points],
        index=pd.DatetimeIndex([stamp for stamp, _, _ in points]),
    )


def earliest_covered(store: JanusStore) -> datetime | None:
    row = store.connection.execute("SELECT MIN(published_at) FROM observation").fetchone()
    if row is None or row[0] is None:
        return None
    return datetime.fromisoformat(row[0])


def _breadth(store: JanusStore, as_of: datetime, watchlist: Sequence[str]) -> dict[str, Any]:
    """Above/below counts plus the breadth value the regime label also uses."""

    above: list[str] = []
    below: list[str] = []
    missing: list[str] = []
    ids: list[str] = []
    for entity_id in watchlist:
        points = _price_points(store, entity_id, as_of)
        close = _series(points)
        moving_average = close.rolling(TREND_WINDOW, min_periods=TREND_WINDOW).mean()
        last = float(moving_average.iloc[-1]) if len(moving_average) else float("nan")
        if len(points) < TREND_WINDOW or not math.isfinite(last):
            missing.append(entity_id)
            continue
        ids.append(points[-1][2])
        (above if points[-1][1] > last else below).append(entity_id)
    covered = len(above) + len(below)
    return {
        "value": len(above) / covered if covered else None,
        "above": above,
        "missing": missing,
        "ids": ids,
        "covered": covered,
    }


def _breadth_section(reading: dict[str, Any], as_of: datetime) -> dict[str, Any]:
    stamp = _stamp(as_of)
    if not reading["covered"]:
        if not reading["missing"]:
            return {
                "name": "breadth",
                "lines": [
                    _insufficient(
                        "no watchlist configured (set [data] watchlist or pass --watchlist)",
                        stamp,
                        subject="breadth",
                        reason="no_watchlist",
                    )
                ],
            }
        return {
            "name": "breadth",
            "lines": [
                _insufficient(
                    f"no watchlist entity has {TREND_WINDOW} daily closes at or before {stamp} "
                    f"({len(reading['missing'])} checked)",
                    stamp,
                    subject="breadth",
                    reason="history_short",
                    window=TREND_WINDOW,
                    checked=len(reading["missing"]),
                )
            ],
        }

    detail = (
        f"{len(reading['above'])}/{reading['covered']} watchlist entities above their "
        f"{TREND_WINDOW}-day MA"
    )
    if reading["missing"]:
        detail += f"; {len(reading['missing'])} without {TREND_WINDOW} daily closes"
    source = ",".join(reading["ids"])
    text = f"breadth={_num(reading['value'], 3)} ({detail}) [source={source} as_of={stamp}]"
    values = {
        "kind": "breadth",
        "value": reading["value"],
        "above": len(reading["above"]),
        "covered": reading["covered"],
        "missing": len(reading["missing"]),
        "window": TREND_WINDOW,
    }
    return {"name": "breadth", "lines": [_fact(text, source, stamp, values)]}


def _regime_section(
    store: JanusStore, as_of: datetime, benchmark: str, breadth: float | None
) -> dict[str, Any]:
    stamp = _stamp(as_of)
    points = _price_points(store, benchmark, as_of)
    if len(points) < TREND_WINDOW:
        return {
            "name": "regime",
            "lines": [
                _insufficient(
                    f"{len(points)} {benchmark} price observations at or before {stamp}; "
                    f"a 50/200-day trend needs {TREND_WINDOW}",
                    stamp,
                    subject="regime",
                    reason="history_short",
                    benchmark=benchmark,
                    observations=len(points),
                    window=TREND_WINDOW,
                )
            ],
        }

    close = _series(points)
    volatility = float(realized_volatility(close, VOLATILITY_WINDOW).dropna().iloc[-1])
    trend = float(trend_strength(close).dropna().iloc[-1])
    # 0.5 is classify_regime's own "no breadth evidence" default.
    breadth_value = 0.5 if breadth is None else breadth
    label = classify_regime(
        volatility=volatility, trend=trend, breadth=breadth_value
    )
    source = points[-1][2]
    text = (
        f"regime={label} volatility={_num(volatility)} trend={_num(trend)} "
        f"breadth={_num(breadth_value, 3)} benchmark={benchmark} "
        f"[source={source} as_of={stamp}]"
    )
    values = {
        "kind": "regime",
        "regime": label,
        "volatility": volatility,
        "trend": trend,
        "breadth": breadth_value,
        "benchmark": benchmark,
        "trend_window": TREND_WINDOW,
        "volatility_window": VOLATILITY_WINDOW,
    }
    return {"name": "regime", "lines": [_fact(text, source, stamp, values)]}


def _changes_section(
    store: JanusStore, as_of: datetime, watchlist: Sequence[str]
) -> dict[str, Any]:
    stamp = _stamp(as_of)
    window_start = as_of - timedelta(days=CHANGE_DAYS)
    lines: list[dict[str, Any]] = []
    for entity_id in watchlist:
        rows = [
            row
            for row in store.query_observations_as_of(entity_id, as_of)
            if row.published_at > window_start
        ]
        if not rows:
            continue
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.kind.value] = counts.get(row.kind.value, 0) + 1
        kinds = ", ".join(f"{kind}={counts[kind]}" for kind in sorted(counts))
        prices = sorted(
            (row.published_at, float(row.value["close"]), row.id)
            for row in rows
            if row.kind is ObservationKind.price and "close" in row.value
        )
        change = ""
        close_value: float | None = None
        change_pct: float | None = None
        if len(prices) >= 2 and prices[0][1]:
            change_pct = (prices[-1][1] / prices[0][1] - 1.0) * 100.0
            close_value = prices[-1][1]
            change = (
                f"; close {_num(close_value)} change_{CHANGE_DAYS}d="
                f"{_num(change_pct)}%"
            )
        elif prices:
            close_value = prices[-1][1]
            change = f"; close {_num(close_value)}"
        source = (
            ",".join(dict.fromkeys([prices[0][2], prices[-1][2]]))
            if prices
            else rows[0].id
        )
        text = (
            f"{entity_id}: {len(rows)} observations in the {CHANGE_DAYS} days to {stamp} "
            f"({kinds}){change} [source={source} as_of={stamp}]"
        )
        values = {
            "kind": "entity_change",
            "entity_id": entity_id,
            "count": len(rows),
            "days": CHANGE_DAYS,
            "kinds": dict(counts),
            "close": close_value,
            "change_pct": change_pct,
        }
        lines.append(_fact(text, source, stamp, values))

    if not lines:
        what = (
            "no watchlist configured"
            if not watchlist
            else f"no stored observations for the watchlist in the {CHANGE_DAYS} days to {stamp}"
        )
        if not watchlist:
            line = _insufficient(
                what, stamp, subject="changes", reason="no_watchlist"
            )
        else:
            line = _insufficient(
                what, stamp, subject="changes", reason="no_recent", days=CHANGE_DAYS
            )
        return {"name": "watchlist changes", "lines": [line]}
    return {"name": "watchlist changes", "lines": lines}


def _thesis_section(
    theses: Sequence[Thesis],
    as_of: datetime,
    entities: Sequence[str] = (),
    predictions: Sequence[Prediction] = (),
) -> dict[str, Any]:
    stamp = _stamp(as_of)
    # A brief is about its watchlist. An alert about an entity the brief does
    # not cover buries the ones it does — on the entity page it listed every
    # open belief in the store. An empty watchlist keeps the store-wide read.
    scope = set(entities)
    theses = [thesis for thesis in theses if not scope or thesis.entity_id in scope]
    # ``created_at`` is when the system came to believe it: a thesis written
    # after ``as_of`` about an earlier date is still lookahead.
    visible = [
        thesis
        for thesis in theses
        if thesis.as_of <= as_of and thesis.created_at <= as_of
    ]
    alerts = sorted(
        (thesis for thesis in visible if thesis.status in ALERT_STATUSES),
        key=lambda thesis: (thesis.entity_id, thesis.id),
    )
    # A belief alert is more useful with the probabilities recorded against
    # it. Only predictions visible at the same cut count, and the same
    # lookahead rule applies to their ``created_at``.
    recorded: dict[str, list[Prediction]] = {}
    for prediction in predictions:
        if prediction.as_of <= as_of and prediction.created_at <= as_of:
            recorded.setdefault(prediction.thesis_id, []).append(prediction)
    if not alerts:
        # A closed record is not an alert, but it is still evidence. Saying
        # "no belief" would erase it; the count lets the reader point at the
        # beliefs that exist.
        where = f"for the watchlist at or before {stamp}" if scope else f"stored at or before {stamp}"
        what = (
            f"no open thesis {where} ({len(visible)} recorded, none open)"
            if visible
            else f"no open thesis {where}"
        )
        return {
            "name": "thesis alerts",
            "lines": [
                _insufficient(
                    what,
                    stamp,
                    subject="thesis",
                    reason="no_open_thesis",
                    recorded=len(visible),
                )
            ],
        }

    lines: list[dict[str, Any]] = []
    for thesis in alerts:
        source = f"thesis:{thesis.id}"
        text = (
            f"{thesis.entity_id} thesis={thesis.id} status={thesis.status.value} "
            f"horizon={thesis.horizon}: {thesis.statement} "
            f"[source={source} as_of={_stamp(thesis.as_of)}]"
        )
        values: dict[str, Any] = {
            "kind": "thesis",
            "entity_id": thesis.entity_id,
            "thesis_id": thesis.id,
            "status": thesis.status.value,
            "horizon": thesis.horizon,
            "statement": thesis.statement,
            "as_of": _stamp(thesis.as_of),
            "created_at": _stamp(thesis.created_at),
        }
        if thesis.falsifiers:
            values["falsifier"] = thesis.falsifiers[0]
            values["falsifier_count"] = len(thesis.falsifiers)
        related = sorted(
            recorded.get(thesis.id, []),
            key=lambda prediction: (prediction.horizon, prediction.target, prediction.id),
        )
        if related:
            values["probabilities"] = [
                {
                    "target": prediction.target,
                    "horizon": prediction.horizon,
                    "probability": prediction.probability,
                }
                for prediction in related[:4]
            ]
            values["probabilities_total"] = len(related)
        lines.append(_fact(text, source, stamp, values))
    return {"name": "thesis alerts", "lines": lines}


def render_market_brief(
    store: JanusStore,
    as_of: datetime,
    *,
    watchlist: Sequence[str] = (),
    benchmark: str = "SPY",
) -> dict[str, Any]:
    """Render the four sections at ``as_of`` without touching the wall clock."""

    earliest = earliest_covered(store)
    if earliest is not None and as_of < earliest:
        raise BriefRangeError(
            f"as-of {_stamp(as_of)} is earlier than the store's earliest covered date "
            f"{_stamp(earliest)}; nothing can be rendered before coverage begins"
        )

    entities = sorted(dict.fromkeys(watchlist))
    breadth = _breadth(store, as_of, entities)
    return {
        "as_of": _stamp(as_of),
        "sections": [
            _regime_section(store, as_of, benchmark, breadth["value"]),
            _breadth_section(breadth, as_of),
            _changes_section(store, as_of, entities),
            _thesis_section(
                store.list_theses(),
                as_of,
                entities,
                store.list_predictions(as_of=as_of),
            ),
        ],
    }


def render_text(payload: dict[str, Any]) -> str:
    lines = [
        f"brief as_of={payload['as_of']}",
        "render_time=omitted (as_of is the only clock; output is byte-identical per run)",
    ]
    for section in payload["sections"]:
        lines.append("")
        lines.append(f"## {section['name']}")
        lines.extend(line["text"] for line in section["lines"])
    return "\n".join(lines)
