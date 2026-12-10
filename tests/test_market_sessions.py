"""Market-session reads from the registry (#64).

The registry already names each venue's timezone; these tests pin the UTC
session window that follows, including a holiday, a weekend, a Hong Kong
half-day and a calendar revision selected by ``as_of``. A venue with no fixture
is a typed refusal that names both the MIC and the date.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from janus.data.calendars import CalendarStore
from janus.markets import (
    MARKETS,
    MarketCalendarError,
    MarketClosed,
    is_trading_day,
    market_close,
    session_bounds,
)

ROOT = Path(__file__).resolve().parents[1]


def _calendar(
    root: Path,
    mic: str,
    retrieved_at: str,
    *,
    timezone_name: str,
    close: str = "16:00",
    breaks: list[list[str]] | None = None,
    holidays: list[dict] | None = None,
    half_days: list[dict] | None = None,
) -> None:
    directory = root / mic
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "mic": mic,
        "name": mic,
        "exchange_aliases": [mic],
        "timezone": timezone_name,
        "retrieved_at": retrieved_at,
        "source_uri": f"https://example.invalid/{mic}",
        "covered_years": [2026],
        "default_session": {
            "open": "09:30",
            "close": close,
            "breaks": breaks or [],
        },
        "holidays": holidays or [],
        "half_days": half_days or [],
    }
    path = directory / f"{retrieved_at[:10]}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture()
def calendars(tmp_path: Path) -> CalendarStore:
    _calendar(
        tmp_path,
        "XNYS",
        "2025-11-20T00:00:00Z",
        timezone_name="America/New_York",
        holidays=[{"date": "2026-01-01", "name": "New Year's Day"}],
        half_days=[{"date": "2026-11-27", "close": "13:00"}],
    )
    _calendar(
        tmp_path,
        "XSHG",
        "2025-11-20T00:00:00Z",
        timezone_name="Asia/Shanghai",
        close="15:00",
        breaks=[["11:30", "13:00"]],
        holidays=[{"date": "2026-02-17", "name": "Spring Festival"}],
    )
    _calendar(
        tmp_path,
        "XHKG",
        "2025-11-20T00:00:00Z",
        timezone_name="Asia/Hong_Kong",
        breaks=[["12:00", "13:00"]],
        holidays=[{"date": "2026-02-17", "name": "Lunar New Year Day 1"}],
    )
    # A later revision adds the Lunar New Year Eve half-day, exactly as the
    # committed examples do; the earlier revision must not see it.
    _calendar(
        tmp_path,
        "XHKG",
        "2026-01-15T00:00:00Z",
        timezone_name="Asia/Hong_Kong",
        breaks=[["12:00", "13:00"]],
        holidays=[{"date": "2026-02-17", "name": "Lunar New Year Day 1"}],
        half_days=[{"date": "2026-02-16", "close": "12:00"}],
    )
    return CalendarStore(tmp_path)


def test_normal_sessions_are_utc_to_the_minute(calendars: CalendarStore) -> None:
    opened, closed = session_bounds("XNYS", date(2026, 1, 2), calendars=calendars)
    assert opened == datetime(2026, 1, 2, 14, 30, tzinfo=timezone.utc)
    assert closed == datetime(2026, 1, 2, 21, 0, tzinfo=timezone.utc)

    # Shanghai has no daylight saving; Hong Kong closes an hour after it.
    assert session_bounds("XSHG", date(2026, 1, 5), calendars=calendars) == (
        datetime(2026, 1, 5, 1, 30, tzinfo=timezone.utc),
        datetime(2026, 1, 5, 7, 0, tzinfo=timezone.utc),
    )
    assert session_bounds("XHKG", date(2026, 1, 5), calendars=calendars) == (
        datetime(2026, 1, 5, 1, 30, tzinfo=timezone.utc),
        datetime(2026, 1, 5, 8, 0, tzinfo=timezone.utc),
    )
    for code in ("XNYS", "XSHG", "XHKG"):
        assert is_trading_day(code, date(2026, 1, 5), calendars=calendars)


def test_holiday_and_weekend_are_typed_closed_refusals(
    calendars: CalendarStore,
) -> None:
    assert not is_trading_day("XNYS", date(2026, 1, 1), calendars=calendars)
    assert not is_trading_day("XSHG", date(2026, 2, 17), calendars=calendars)
    assert not is_trading_day("XHKG", date(2026, 2, 17), calendars=calendars)
    assert not is_trading_day("XHKG", date(2026, 1, 3), calendars=calendars)

    with pytest.raises(MarketClosed) as holiday:
        session_bounds("XSHG", date(2026, 2, 17), calendars=calendars)
    assert holiday.value.mic == "XSHG"
    assert holiday.value.day == date(2026, 2, 17)
    assert "Spring Festival" in str(holiday.value)

    with pytest.raises(MarketClosed) as weekend:
        session_bounds("XHKG", date(2026, 1, 3), calendars=calendars)
    assert weekend.value.reason == "weekend"


def test_hk_half_day_keeps_its_early_close(calendars: CalendarStore) -> None:
    assert is_trading_day("XHKG", date(2026, 2, 16), calendars=calendars)

    opened, closed = session_bounds("XHKG", date(2026, 2, 16), calendars=calendars)
    assert opened == datetime(2026, 2, 16, 1, 30, tzinfo=timezone.utc)
    assert closed == datetime(2026, 2, 16, 4, 0, tzinfo=timezone.utc)
    assert market_close("XHKG", date(2026, 2, 16), calendars=calendars) == closed


def test_the_committed_examples_serve_the_documented_call() -> None:
    """The docs example must run against the calendars this repo ships.

    XNYS has a registry row but no fixture under ``examples/calendars/``, and
    the shipped ``XNAS`` fixture is not a registry code, so ``XHKG`` is the one
    venue both halves of the lookup serve end to end.
    """

    store = CalendarStore(ROOT / "examples" / "calendars")
    assert session_bounds("XHKG", date(2026, 2, 16), calendars=store) == (
        datetime(2026, 2, 16, 1, 30, tzinfo=timezone.utc),
        datetime(2026, 2, 16, 4, 0, tzinfo=timezone.utc),
    )
    assert market_close("XHKG", date(2026, 1, 5), calendars=store) == datetime(
        2026, 1, 5, 8, 0, tzinfo=timezone.utc
    )


def test_as_of_selects_the_calendar_revision(calendars: CalendarStore) -> None:
    before = datetime(2025, 12, 1, tzinfo=timezone.utc)
    after = datetime(2026, 2, 1, tzinfo=timezone.utc)

    # The 2025-11-20 revision has no half-day; the 2026-01-15 revision does.
    assert session_bounds(
        "XHKG", date(2026, 2, 16), as_of=before, calendars=calendars
    ) == (
        datetime(2026, 2, 16, 1, 30, tzinfo=timezone.utc),
        datetime(2026, 2, 16, 8, 0, tzinfo=timezone.utc),
    )
    assert session_bounds(
        "XHKG", date(2026, 2, 16), as_of=after, calendars=calendars
    )[1] == datetime(2026, 2, 16, 4, 0, tzinfo=timezone.utc)


def test_an_unregistered_market_names_the_code_and_date(
    calendars: CalendarStore,
) -> None:
    with pytest.raises(MarketCalendarError) as caught:
        is_trading_day("XLON", date(2026, 1, 5), calendars=calendars)

    message = str(caught.value)
    assert "XLON" in message
    assert "2026-01-05" in message
    assert "known codes" in message


def test_a_missing_fixture_is_not_defaulted_to_new_york(tmp_path: Path) -> None:
    empty = CalendarStore(tmp_path)

    with pytest.raises(MarketCalendarError) as caught:
        session_bounds("XNYS", date(2026, 1, 5), calendars=empty)

    message = str(caught.value)
    assert "XNYS" in message
    assert "2026-01-05" in message
    assert "unknown MIC" in message


def test_bounds_are_minute_aligned_and_ordered_for_every_registered_market(
    calendars: CalendarStore,
) -> None:
    for code, market in MARKETS.items():
        opened, closed = session_bounds(code, date(2026, 1, 5), calendars=calendars)
        assert opened.second == closed.second == 0
        assert opened.tzinfo is timezone.utc
        assert closed > opened
        assert market.timezone  # the registry row is the source of the zone
