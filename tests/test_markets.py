from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import janus.markets as markets
from janus.data.calendars import CalendarStore
from janus.markets import MARKETS, Market, known_codes, resolve_market

ROOT = Path(__file__).resolve().parents[1]


def test_registry_rows() -> None:
    assert MARKETS["XNYS"] == Market("XNYS", "America/New_York", "USD", "")
    assert MARKETS["XSHG"] == Market("XSHG", "Asia/Shanghai", "CNY", ".SS")
    assert MARKETS["XHKG"] == Market("XHKG", "Asia/Hong_Kong", "HKD", ".HK")


def test_registry_resolves_case_insensitively() -> None:
    assert resolve_market("xshg") is MARKETS["XSHG"]
    assert resolve_market(" Xhkg ") is MARKETS["XHKG"]


def test_registry_resolves_through_the_calendar_alias_table() -> None:
    store = CalendarStore(ROOT / "examples" / "calendars")

    assert resolve_market("HKEX", calendars=store) is MARKETS["XHKG"]
    assert resolve_market("Hong Kong", calendars=store) is MARKETS["XHKG"]


def test_unknown_lists_codes() -> None:
    with pytest.raises(ValueError) as excinfo:
        resolve_market("XLON")

    message = str(excinfo.value)
    assert "XLON" in message
    for code in known_codes():
        assert code in message
    assert "XNYS" in message


def test_unknown_never_defaults() -> None:
    with pytest.raises(ValueError):
        resolve_market("")
    with pytest.raises(ValueError):
        resolve_market("NASDAQ")  # a fixture MIC with no registry row


def test_timezone_valid() -> None:
    for market in MARKETS.values():
        assert ZoneInfo(market.timezone).key == market.timezone
        assert market.currency.isupper() and len(market.currency) == 3
        assert market.yahoo_suffix in ("", ".SS", ".HK")


def test_fixture_covered_market_resolves_from_calendars() -> None:
    store = CalendarStore(ROOT / "examples" / "calendars")

    assert "XHKG" in store.mics()
    assert resolve_market("XHKG", calendars=store).currency == "HKD"


def test_no_inference() -> None:
    source = Path(markets.__file__).read_text(encoding="utf-8")

    for literal in ("USD", "CNY", "HKD"):
        lines = [line.strip() for line in source.splitlines() if literal in line]
        assert lines, literal
        for line in lines:
            assert line.startswith('"X'), line
            assert "Market(" in line, line
