"""Offline A-share/HK end to end for ``panel:market`` (#826).

``AkShareSource`` gets an injected ``rows_fetcher`` and the panel's market
travels from ``features materialize --market`` into the stored vector and out
through ``JanusService.market_panel``. No vendor package and no socket.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.analysis.panel_features import MARKET_PANEL_ENTITY
from janus.cli import app
from janus.data.calendars import CalendarStore
from janus.data.china import AkShareSource
from janus.markets import (
    MarketCalendarError,
    is_trading_day,
    session_bounds,
)
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()


T = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)
START = datetime(2025, 1, 1, tzinfo=timezone.utc)
END = datetime(2026, 2, 28, tzinfo=timezone.utc)
REGIMES = {"risk-on", "risk-off", "range", "high-vol"}
DECLARED = {
    "regime": "range",
    "breadth": {"percent_above_ma": 0.5},
    "volatility": {"realized": 0.1},
    "indices": {"SPY": 500.0},
}


def _days(count: int = 210) -> list[date]:
    """Weekdays ascending, ending Friday 2026-02-27."""

    days: list[date] = []
    cursor = date(2026, 2, 27)
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(days))


def _closes(count: int = 210, base: float = 100.0) -> list[float]:
    return [
        round(base * (1 + 0.0004 * i) + math.sin(i / 9), 6) for i in range(count)
    ]


def _price(
    entity: str,
    day: date,
    close: float,
    *,
    published_at: datetime | None = None,
    mic: str | None = None,
    unit: str | None = None,
) -> Observation:
    stamp = published_at or datetime.combine(
        day, time(23, 59), tzinfo=timezone.utc
    )
    value = {
        "date": day.isoformat(),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1000.0,
    }
    if mic is not None:
        value.update(
            mic=mic, currency=unit, amount_unit=unit, volume_unit="shares"
        )
    return Observation(
        id=f"{entity}:{day.isoformat()}",
        entity_id=entity,
        kind=ObservationKind.price,
        source="fixture",
        published_at=stamp,
        value=value,
        unit=unit,
        raw_hash=f"{entity}-{day.isoformat()}",
    )


def _seed(db: Path, entity: str = "SPY", base: float = 100.0) -> None:
    store = JanusStore(str(db))
    try:
        store.insert_observations(
            [
                _price(entity, day, close)
                for day, close in zip(_days(), _closes(base=base))
            ]
        )
    finally:
        store.close()


def _materialize(db: Path, entity: str, as_of: datetime, *extra: str):
    return runner.invoke(
        app,
        [
            "features", "materialize", "--from-store",
            "--entity-id", entity,
            "--as-of", as_of.isoformat(),
            "--db", str(db),
            "--json",
            *extra,
        ],
    )


def _declare(db: Path, payload: dict[str, object]):
    path = db.parent / "features.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "panel:market",
            "--as-of", T.isoformat(),
            "--features", str(path),
            "--db", str(db),
            "--json",
        ],
    )


def _feature_rows(db: Path) -> int:
    if not db.exists():
        return 0
    connection = sqlite3.connect(str(db))
    try:
        row = connection.execute("SELECT COUNT(*) FROM feature_value").fetchone()
    except sqlite3.OperationalError:
        return 0
    finally:
        connection.close()
    return int(row[0])


def _ak_rows(entity: str, start: datetime, end: datetime) -> list[dict]:
    base = 1500.0 if entity.endswith(".SH") else 400.0
    return [
        {
            "date": day.isoformat(),
            "open": close * 0.99,
            "high": close * 1.01,
            "low": close * 0.98,
            "close": close,
            "volume": 1000 + index,
        }
        for index, (day, close) in enumerate(
            zip(_days(), _closes(base=base))
        )
    ]


def _plain(text: str) -> str:
    """Drop rich/click ANSI styling so option names survive wrapping checks."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("XSHG", "XSHG"),
        ("XHKG", "XHKG"),
        ("xshg", "XSHG"),
        ("HKEX", "XHKG"),
        (None, "XNYS"),
    ],
)
def test_market_option_round_trips_to_the_dashboard(
    tmp_path: Path, requested: str | None, expected: str
) -> None:
    db = tmp_path / "janus.db"
    _seed(db)
    extra = ["--benchmark", "SPY"]
    if requested is not None:
        extra += ["--market", requested]

    result = _materialize(db, "panel:market", T, *extra)

    assert result.exit_code == 0, result.output
    snapshot = FeatureStore(JanusStore(str(db))).snapshot(MARKET_PANEL_ENTITY, T)
    assert snapshot["features"]["market"] == expected
    dashboard = JanusService(JanusStore(str(db))).market_panel(T.isoformat())
    assert dashboard["market"] == expected


def test_a_stored_vector_without_market_still_renders_xnys(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"

    result = _declare(db, DECLARED)

    assert result.exit_code == 0, result.output
    dashboard = JanusService(JanusStore(str(db))).market_panel(T.isoformat())
    assert dashboard["market"] == "XNYS"


@pytest.mark.parametrize(
    ("entity", "market", "currency", "mic", "base"),
    [
        ("600519.SH", "XSHG", "CNY", "XSHG", 1500.0),
        ("00700.HK", "XHKG", "HKD", "XHKG", 400.0),
    ],
)
def test_offline_china_end_to_end(
    tmp_path: Path,
    entity: str,
    market: str,
    currency: str,
    mic: str,
    base: float,
) -> None:
    db = tmp_path / "janus.db"
    source = AkShareSource(rows_fetcher=_ak_rows)
    observations = source.fetch(entity, START, END)

    assert len(observations) == 210
    assert all(item.unit == currency for item in observations)
    assert all(item.value["mic"] == mic for item in observations)
    store = JanusStore(str(db))
    try:
        store.insert_observations(observations)
    finally:
        store.close()

    result = _materialize(
        db, "panel:market", T, "--benchmark", entity, "--market", market
    )

    assert result.exit_code == 0, result.output
    store = JanusStore(str(db))
    snapshot = FeatureStore(store).snapshot(MARKET_PANEL_ENTITY, T)
    assert snapshot["features"]["market"] == market
    dashboard = JanusService(store).market_panel(T.isoformat())
    assert dashboard["market"] == market
    assert dashboard["indices"][entity] == _closes(base=base)[-1]
    assert dashboard["regime"] in REGIMES
    assert 0.0 <= dashboard["breadth"]["percent_above_ma"] <= 1.0
    assert dashboard["volatility"]["realized"] >= 0.0


@pytest.mark.parametrize(
    ("mic", "symbol"),
    [("XNYS", "SPY"), ("XSHG", "600519.SH"), ("XHKG", "00700.HK")],
)
def test_as_of_cut_in_all_three_markets(
    tmp_path: Path, mic: str, symbol: str
) -> None:
    days = _days()
    prior = _closes()
    last_visible = round(prior[-1] + 7.0, 6)

    def build(name: str, future_close: float) -> Path:
        db = tmp_path / name
        store = JanusStore(str(db))
        try:
            store.insert_observations(
                [_price(symbol, day, close) for day, close in zip(days, prior)]
                + [
                    _price(symbol, date(2026, 3, 2), last_visible, published_at=T),
                    _price(
                        symbol,
                        date(2026, 3, 3),
                        future_close,
                        published_at=datetime(
                            2026, 3, 3, tzinfo=timezone.utc
                        ),
                    ),
                ]
            )
        finally:
            store.close()
        return db

    first = build("first.db", 999.0)
    second = build("second.db", 1000.0)
    one = _materialize(
        first, "panel:market", T, "--benchmark", symbol, "--market", mic
    )
    two = _materialize(
        second, "panel:market", T, "--benchmark", symbol, "--market", mic
    )

    assert one.exit_code == 0, one.output
    assert two.exit_code == 0, two.output
    payload_one = json.loads(one.stdout)
    payload_two = json.loads(two.stdout)
    assert payload_one["features_hash"] == payload_two["features_hash"]
    assert payload_one["source_hash"] == payload_two["source_hash"]
    store = JanusStore(str(first))
    snapshot = FeatureStore(store).snapshot(MARKET_PANEL_ENTITY, T)
    assert snapshot["features"]["market"] == mic
    assert snapshot["features"]["indices"][symbol] == last_visible


def test_unknown_market_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        [
            "features", "materialize", "--from-store",
            "--entity-id", "panel:market",
            "--market", "XLON",
            "--benchmark", "SPY",
            "--as-of", T.isoformat(),
            "--db", str(db),
        ],
    )

    assert result.exit_code == 2
    assert "XLON" in result.output
    assert T.date().isoformat() in result.output
    for mic in ("XNYS", "XSHG", "XHKG"):
        assert mic in result.output
    assert _feature_rows(db) == 0


def test_market_option_misuse_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    values = tmp_path / "features.json"
    values.write_text(json.dumps(DECLARED), encoding="utf-8")
    base = [
        "features", "materialize", "--as-of", T.isoformat(), "--db", str(db)
    ]
    cases = [
        ["--from-store", "--entity-id", "ACME", "--market", "XSHG"],
        ["--from-store", "--entity-id", "panel:sector", "--market", "XSHG"],
        [
            "--features", str(values),
            "--entity-id", "panel:market",
            "--market", "XSHG",
        ],
    ]
    for extra in cases:
        result = runner.invoke(app, [*base, *extra])
        assert result.exit_code == 2, result.output
        output = re.sub(r"[\s\u2502]+", "", _plain(result.output))
        assert "--market" in output
        assert "panel:market" in output
        assert _feature_rows(db) == 0


def test_stored_invalid_market_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    result = _declare(db, {**DECLARED, "market": "XLON"})
    assert result.exit_code == 0, result.output

    with pytest.raises(ValueError) as excinfo:
        JanusService(JanusStore(str(db))).market_panel(T.isoformat())

    message = str(excinfo.value)
    assert "XLON" in message
    for mic in ("XNYS", "XSHG", "XHKG"):
        assert mic in message


def test_calendar_refusals_stay_typed_without_fixtures(tmp_path: Path) -> None:
    calendars = CalendarStore(tmp_path)
    day = date(2026, 2, 2)
    for code in ("XSHG", "XHKG"):
        with pytest.raises(MarketCalendarError) as bounds_error:
            session_bounds(code, day, calendars=calendars)
        assert code in str(bounds_error.value)
        assert day.isoformat() in str(bounds_error.value)
        with pytest.raises(MarketCalendarError) as day_error:
            is_trading_day(code, day, calendars=calendars)
        assert code in str(day_error.value)
        assert day.isoformat() in str(day_error.value)
    with pytest.raises(MarketCalendarError) as unknown_error:
        is_trading_day("XLON", day, calendars=calendars)
    assert "XLON" in str(unknown_error.value)
    assert day.isoformat() in str(unknown_error.value)
