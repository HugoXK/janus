from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from janus.data.calendars import CalendarStore
from janus.data.yfinance_source import YFinanceSource, resolve_ticker_market
from janus.markets import MARKETS
from janus.memory.models import ObservationKind


def _frame() -> pd.DataFrame:
    index = pd.to_datetime(["2026-01-02", "2026-01-03"])
    return pd.DataFrame(
        {
            "Open": [99.0, 100.0],
            "High": [102.0, 103.0],
            "Low": [98.0, 99.0],
            "Close": [100.0, 101.0],
            "Adj Close": [99.0, 100.0],
            "Volume": [1000.0, 1100.0],
        },
        index=index,
    )


def test_yfinance_maps_frame_and_adjusted_close() -> None:
    source = YFinanceSource(history_fetcher=lambda ticker, start, end: _frame())
    rows = source.fetch(
        "AAPL",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, tzinfo=timezone.utc),
    )

    assert len(rows) == 2
    first = rows[0]
    assert first.id == "yfinance:price:AAPL:2026-01-02"
    assert first.kind is ObservationKind.price
    assert first.source == "yfinance"
    assert first.value["close"] == 100.0
    assert first.value["adj_close"] == 99.0
    assert first.confidence == 0.7
    assert first.published_at.hour == 23


def test_yfinance_asks_for_the_day_after_an_inclusive_end(monkeypatch) -> None:
    import sys
    import types

    seen: dict[str, str] = {}

    class Ticker:
        def __init__(self, symbol: str) -> None:
            self.symbol = symbol

        def history(self, **kwargs) -> pd.DataFrame:
            seen.update(kwargs)
            return pd.DataFrame()

    module = types.ModuleType("yfinance")
    module.Ticker = Ticker
    monkeypatch.setitem(sys.modules, "yfinance", module)

    source = YFinanceSource()
    source.fetch(
        "AAPL",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, 23, 59, 59, tzinfo=timezone.utc),
    )

    # yfinance's ``end`` is exclusive; every Janus window is inclusive.
    assert str(seen["start"]) == "2026-01-01"
    assert seen["end"] == "2026-01-05"


def test_empty_frame_returns_nothing() -> None:
    source = YFinanceSource(history_fetcher=lambda ticker, start, end: pd.DataFrame())
    rows = source.fetch(
        "AAPL",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    assert rows == []


def test_hk_ticker_is_quoted_in_hkd_and_passes_through_unchanged() -> None:
    seen: list[str] = []

    def fetch(ticker: str, start, end):
        seen.append(ticker)
        return _frame()

    rows = YFinanceSource(history_fetcher=fetch).fetch(
        "0700.HK",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    assert seen == ["0700.HK"]
    assert {row.unit for row in rows} == {"HKD"}


def test_us_ticker_keeps_the_existing_usd_unit() -> None:
    rows = YFinanceSource(history_fetcher=lambda ticker, start, end: _frame()).fetch(
        "AAPL",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    assert {row.unit for row in rows} == {"USD"}


def test_a_market_code_or_alias_resolves_to_the_same_registry_row() -> None:
    assert resolve_ticker_market("0700.HK") is MARKETS["XHKG"]
    assert resolve_ticker_market("XHKG") is MARKETS["XHKG"]
    assert resolve_ticker_market("HKEX") is MARKETS["XHKG"]
    assert resolve_ticker_market("600519.SS") is MARKETS["XSHG"]


def test_an_unknown_suffix_is_refused_before_any_fetch() -> None:
    calls: list[str] = []

    def fetch(ticker: str, start, end):
        calls.append(ticker)
        return _frame()

    source = YFinanceSource(history_fetcher=fetch)
    with pytest.raises(ValueError, match=r"\.HK"):
        source.fetch(
            "0700.XX",
            datetime(2026, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 1, 4, tzinfo=timezone.utc),
        )
    assert calls == []


def test_xhkg_calendar_session_keeps_its_timezone_and_status() -> None:
    store = CalendarStore(Path(__file__).parents[1] / "examples" / "calendars")
    session = store.session(
        "XHKG",
        date(2026, 1, 15),
        as_of=datetime(2026, 1, 20, tzinfo=timezone.utc),
    )
    assert session.timezone == "Asia/Hong_Kong"
    assert session.status == "session"
