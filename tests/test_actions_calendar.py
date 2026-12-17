"""Calendar validation for corporate-action ex-dates (#911).

The ex-date is the action's UTC ``effective_at`` converted to the market's
IANA timezone; ``markets.session_bounds`` decides whether that local date is a
trading day. A closed day is ``MarketClosed``, a missing fixture or uncovered
year is ``MarketCalendarError``, and neither ever falls back to XNYS or an
implicit open session.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.calendars import CalendarStore
from janus.markets import MarketCalendarError, MarketClosed
from janus.memory.corporate_actions import CorporateAction, CorporateActionLedger
from janus.memory.store import JanusStore

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()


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
        "default_session": {"open": "09:30", "close": close, "breaks": breaks or []},
        "holidays": holidays or [],
        "half_days": half_days or [],
    }
    path = directory / f"{retrieved_at[:10]}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture()
def calendar_root(tmp_path: Path) -> Path:
    root = tmp_path / "calendars"
    _calendar(
        root,
        "XNYS",
        "2025-11-20T00:00:00Z",
        timezone_name="America/New_York",
        holidays=[{"date": "2026-01-01", "name": "New Year's Day"}],
    )
    _calendar(
        root,
        "XSHG",
        "2025-11-20T00:00:00Z",
        timezone_name="Asia/Shanghai",
        close="15:00",
        breaks=[["11:30", "13:00"]],
        holidays=[{"date": "2026-02-17", "name": "Spring Festival"}],
    )
    _calendar(
        root,
        "XHKG",
        "2025-11-20T00:00:00Z",
        timezone_name="Asia/Hong_Kong",
        breaks=[["12:00", "13:00"]],
        holidays=[{"date": "2026-02-17", "name": "Lunar New Year Day 1"}],
    )
    return root


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _action(
    action_id: str,
    effective_at: datetime,
    *,
    security_id: str = "ACME",
    action_type: str = "split",
    ratio: float = 2.0,
) -> CorporateAction:
    if action_type == "cash_dividend":
        return CorporateAction(
            id=action_id,
            security_id=security_id,
            action_type=action_type,
            effective_at=effective_at,
            cash_amount=ratio,
            currency="USD",
            source="test",
        )
    return CorporateAction(
        id=action_id,
        security_id=security_id,
        action_type=action_type,
        effective_at=effective_at,
        ratio=ratio,
        source="test",
    )


def _ledger(db: Path, actions: list[CorporateAction] | None = None) -> CorporateActionLedger:
    ledger = CorporateActionLedger(JanusStore(str(db)))
    for action in actions or []:
        ledger.add(action)
    return ledger


# --- library API ---------------------------------------------------------


def test_trading_day_passes_and_returns_actions_in_effective_time_order(
    calendar_root: Path, tmp_path: Path
) -> None:
    ledger = _ledger(
        tmp_path / "janus.db",
        [
            _action("b", _utc(2026, 1, 5, 14, 0)),
            _action("a", _utc(2026, 1, 5, 14, 0)),
            _action("c", _utc(2026, 1, 6, 14, 0), action_type="cash_dividend"),
        ],
    )
    actions = ledger.validate_calendar(
        "XNYS", calendars=CalendarStore(calendar_root)
    )
    assert [action.id for action in actions] == ["a", "b", "c"]


def test_weekend_is_market_closed_with_mic_and_date(
    calendar_root: Path, tmp_path: Path
) -> None:
    ledger = _ledger(tmp_path / "janus.db", [_action("sat", _utc(2026, 1, 10, 15, 0))])
    with pytest.raises(MarketClosed) as excinfo:
        ledger.validate_calendar("XNYS", calendars=CalendarStore(calendar_root))
    assert excinfo.value.mic == "XNYS"
    assert excinfo.value.day.isoformat() == "2026-01-10"
    assert excinfo.value.reason == "weekend"
    assert "XNYS" in str(excinfo.value)
    assert "2026-01-10" in str(excinfo.value)


def test_holiday_is_market_closed_with_reason(
    calendar_root: Path, tmp_path: Path
) -> None:
    ledger = _ledger(tmp_path / "janus.db", [_action("nyd", _utc(2026, 1, 1, 15, 0))])
    with pytest.raises(MarketClosed) as excinfo:
        ledger.validate_calendar("XNYS", calendars=CalendarStore(calendar_root))
    assert "XNYS" in str(excinfo.value)
    assert "2026-01-01" in str(excinfo.value)
    assert "New Year's Day" in str(excinfo.value)


def test_security_and_as_of_filters_exclude_other_actions(
    calendar_root: Path, tmp_path: Path
) -> None:
    ledger = _ledger(
        tmp_path / "janus.db",
        [
            _action("ok", _utc(2026, 1, 5, 15, 0), security_id="ACME"),
            # A weekend action that only participates when not filtered out.
            _action("sat", _utc(2026, 1, 10, 15, 0), security_id="BETA"),
            _action("future", _utc(2026, 1, 17, 15, 0), security_id="ACME"),
        ],
    )
    store = CalendarStore(calendar_root)

    by_security = ledger.validate_calendar(
        "XNYS", security_id="ACME", as_of=_utc(2026, 1, 6), calendars=store
    )
    assert [action.id for action in by_security] == ["ok"]

    # Without the as_of cut the weekend BETA action would refuse; the cut
    # stops it before the calendar check.
    before_saturday = ledger.validate_calendar(
        "XNYS", as_of=_utc(2026, 1, 9), calendars=store
    )
    assert [action.id for action in before_saturday] == ["ok"]


def test_empty_action_table_passes(calendar_root: Path, tmp_path: Path) -> None:
    ledger = _ledger(tmp_path / "janus.db")
    assert ledger.validate_calendar("XNYS", calendars=CalendarStore(calendar_root)) == []


def test_local_date_not_utc_date_decides_the_trading_day(
    calendar_root: Path, tmp_path: Path
) -> None:
    # 2026-02-16T16:00Z is 2026-02-17 00:00 in Hong Kong (Lunar New Year).
    ledger = _ledger(
        tmp_path / "janus.db",
        [_action("cny", _utc(2026, 2, 16, 16, 0))],
    )
    with pytest.raises(MarketClosed) as excinfo:
        ledger.validate_calendar("XHKG", calendars=CalendarStore(calendar_root))
    assert excinfo.value.mic == "XHKG"
    assert excinfo.value.day.isoformat() == "2026-02-17"
    assert "XHKG" in str(excinfo.value)
    assert "2026-02-17" in str(excinfo.value)


def test_unknown_and_empty_market_raise_value_error_listing_codes(
    calendar_root: Path, tmp_path: Path
) -> None:
    ledger = _ledger(tmp_path / "janus.db", [_action("ok", _utc(2026, 1, 5, 15, 0))])
    store = CalendarStore(calendar_root)

    with pytest.raises(ValueError) as unknown:
        ledger.validate_calendar("XYZ", calendars=store)
    message = str(unknown.value)
    assert "XYZ" in message
    assert "known codes: " in message
    assert "XNYS" in message

    with pytest.raises(ValueError) as empty:
        ledger.validate_calendar("", calendars=store)
    assert "known codes: " in str(empty.value)
    assert "XNYS" in str(empty.value)


def test_registered_market_without_fixture_is_a_typed_refusal(
    tmp_path: Path,
) -> None:
    # The shipped examples cover XHKG and XNAS only; XNYS/XSHG have registry
    # rows but no fixture, so a pass is never fabricated.
    store = CalendarStore(ROOT / "examples" / "calendars")
    ledger = _ledger(tmp_path / "janus.db", [_action("ok", _utc(2026, 1, 5, 15, 0))])
    with pytest.raises(MarketCalendarError) as excinfo:
        ledger.validate_calendar("XNYS", calendars=store)
    assert not isinstance(excinfo.value, MarketClosed)
    assert excinfo.value.mic == "XNYS"
    assert "2026-01-05" in str(excinfo.value)


def test_uncovered_year_is_a_typed_calendar_refusal(tmp_path: Path) -> None:
    store = CalendarStore(ROOT / "examples" / "calendars")
    ledger = _ledger(tmp_path / "janus.db", [_action("next", _utc(2027, 1, 5, 15, 0))])
    with pytest.raises(MarketCalendarError) as excinfo:
        ledger.validate_calendar("XHKG", calendars=store)
    assert excinfo.value.mic == "XHKG"
    assert "2027-01-05" in str(excinfo.value)


def test_existing_adjustment_behaviour_is_unchanged(calendar_root: Path, tmp_path: Path) -> None:
    ledger = _ledger(
        tmp_path / "janus.db",
        [
            _action("split-1", _utc(2026, 1, 10, 15, 0), ratio=2.0),
            _action("div-1", _utc(2026, 1, 15, 15, 0), action_type="cash_dividend", ratio=0.5),
        ],
    )
    adjustment = ledger.adjustment("ACME", _utc(2026, 1, 20))
    assert adjustment.split_factor == 2.0
    assert adjustment.cash_dividends == 0.5


# --- CLI -----------------------------------------------------------------


def _seed_db(tmp_path: Path) -> Path:
    db = tmp_path / "janus.db"
    _ledger(
        db,
        [
            _action("split-1", _utc(2026, 1, 5, 15, 0)),
            _action("div-1", _utc(2026, 1, 6, 15, 0), action_type="cash_dividend"),
        ],
    )
    return db


def _invoke(*args: str):
    return runner.invoke(app, ["actions", "check", *args])


def test_cli_json_output_is_deterministic_and_has_fixed_shape(
    calendar_root: Path, tmp_path: Path
) -> None:
    db = _seed_db(tmp_path)
    args = (
        "--market", "XNYS",
        "--db", str(db),
        "--calendar-dir", str(calendar_root),
        "--json",
    )
    first = _invoke(*args)
    second = _invoke(*args)
    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert first.output == second.output

    payload = json.loads(first.output)
    assert set(payload) == {"market", "checked", "actions"}
    assert payload["market"] == "XNYS"
    assert payload["checked"] == 2
    assert [row["id"] for row in payload["actions"]] == ["split-1", "div-1"]
    for row in payload["actions"]:
        assert set(row) == {
            "id",
            "security_id",
            "action_type",
            "effective_at",
            "local_date",
            "trading_day",
        }
        assert row["trading_day"] is True
    assert payload["actions"][0]["local_date"] == "2026-01-05"
    assert payload["actions"][0]["effective_at"] == "2026-01-05T15:00:00+00:00"


def test_cli_text_output_lists_id_market_and_local_date(
    calendar_root: Path, tmp_path: Path
) -> None:
    db = _seed_db(tmp_path)
    result = _invoke(
        "--market", "XNYS",
        "--db", str(db),
        "--calendar-dir", str(calendar_root),
    )
    assert result.exit_code == 0, result.output
    lines = result.output.strip().splitlines()
    assert len(lines) == 2
    assert "split-1" in lines[0]
    assert "XNYS" in lines[0]
    assert "2026-01-05" in lines[0]
    assert "div-1" in lines[1]
    assert "2026-01-06" in lines[1]


def test_cli_empty_table_exits_zero_with_checked_zero(
    calendar_root: Path, tmp_path: Path
) -> None:
    db = tmp_path / "empty.db"
    _ledger(db)
    result = _invoke(
        "--market", "XNYS",
        "--db", str(db),
        "--calendar-dir", str(calendar_root),
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload == {"market": "XNYS", "checked": 0, "actions": []}


def test_cli_unknown_or_empty_market_exits_two(
    calendar_root: Path, tmp_path: Path
) -> None:
    db = _seed_db(tmp_path)
    for market in ("XYZ", ""):
        result = _invoke(
            "--market", market,
            "--db", str(db),
            "--calendar-dir", str(calendar_root),
        )
        assert result.exit_code == 2, (market, result.output)
        assert "known codes:" in result.output


def test_cli_naive_as_of_exits_two(calendar_root: Path, tmp_path: Path) -> None:
    db = _seed_db(tmp_path)
    result = _invoke(
        "--market", "XNYS",
        "--as-of", "2026-01-20T00:00:00",
        "--db", str(db),
        "--calendar-dir", str(calendar_root),
    )
    assert result.exit_code == 2, result.output


def test_cli_closed_day_exits_three_with_mic_and_date_on_stderr(
    calendar_root: Path, tmp_path: Path
) -> None:
    db = tmp_path / "janus.db"
    _ledger(db, [_action("cny", _utc(2026, 2, 16, 16, 0))])
    result = _invoke(
        "--market", "XHKG",
        "--db", str(db),
        "--calendar-dir", str(calendar_root),
    )
    assert result.exit_code == 3, result.output
    assert "XHKG" in result.output
    assert "2026-02-17" in result.output


def test_cli_missing_fixture_exits_three_naming_market_and_date(
    tmp_path: Path,
) -> None:
    db = _seed_db(tmp_path)
    result = _invoke(
        "--market", "XNYS",
        "--db", str(db),
        "--calendar-dir", str(ROOT / "examples" / "calendars"),
    )
    assert result.exit_code == 3, result.output
    assert "XNYS" in result.output
    assert "2026-01-05" in result.output


def test_cli_as_of_cut_skips_later_closed_day(
    calendar_root: Path, tmp_path: Path
) -> None:
    db = tmp_path / "janus.db"
    _ledger(
        db,
        [
            _action("ok", _utc(2026, 1, 5, 15, 0)),
            _action("sat", _utc(2026, 1, 10, 15, 0)),
        ],
    )
    result = _invoke(
        "--market", "XNYS",
        "--as-of", "2026-01-09T00:00:00+00:00",
        "--db", str(db),
        "--calendar-dir", str(calendar_root),
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [row["id"] for row in payload["actions"]] == ["ok"]
    assert payload["checked"] == 1
