from __future__ import annotations

import os
import shutil
import subprocess
import sys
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
    listed = {
        code.strip()
        for code in message.split("known codes:", 1)[-1].split(",")
    }
    assert listed == set(known_codes())
    assert "XNYS" in listed
    for code in listed:
        assert resolve_market(code).mic in MARKETS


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


def _known_after(message: str) -> tuple[str, ...]:
    return tuple(
        code.strip() for code in message.split("known codes:", 1)[-1].split(",")
    )


def test_every_known_code_resolves() -> None:
    for code in known_codes():
        market = resolve_market(code)
        assert isinstance(market, Market)
        assert market is MARKETS[market.mic]


def test_a_fixture_mic_without_a_registry_row_is_not_advertised() -> None:
    advertised = {code.casefold() for code in known_codes()}

    assert "xnas" not in advertised
    assert "nasdaq" not in advertised
    with pytest.raises(ValueError) as excinfo:
        resolve_market("XNAS")
    assert {code.casefold() for code in _known_after(str(excinfo.value))} == advertised


def test_calendar_root_honours_the_environment(monkeypatch, tmp_path) -> None:
    fixture_root = tmp_path / "calendars"
    shutil.copytree(ROOT / "examples" / "calendars", fixture_root)
    monkeypatch.setenv("JANUS_CALENDAR_DIR", str(fixture_root))

    assert "hkex" in {code.casefold() for code in known_codes()}
    assert resolve_market("HKEX") is MARKETS["XHKG"]


def test_an_absent_calendar_root_is_deterministic(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("JANUS_CALENDAR_DIR", str(tmp_path / "not-installed"))

    codes = known_codes()
    assert {code.casefold() for code in codes} == {"xhkg", "xnys", "xshg"}
    assert known_codes() == codes
    assert resolve_market("XSHG").currency == "CNY"
    with pytest.raises(ValueError):
        resolve_market("HKEX")


def test_known_codes_is_deterministic_without_fixtures(tmp_path) -> None:
    wheel = tmp_path / "wheel"
    shutil.copytree(ROOT / "core" / "janus", wheel / "janus")
    script = "from janus.markets import known_codes; print(known_codes())"

    run = subprocess.run(
        [sys.executable, "-c", script],
        cwd=wheel,
        env={**os.environ, "PYTHONPATH": str(wheel)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "('XHKG', 'XNYS', 'XSHG')"
