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


def test_every_known_code_resolves() -> None:
    codes = known_codes()

    assert codes == ("XHKG", "XNYS", "XSHG", "hkex", "hong kong")
    for code in codes:
        assert resolve_market(code) in MARKETS.values()
    # A fixture venue the registry has no row for is not a known code.
    with pytest.raises(ValueError):
        resolve_market("XNAS")


def test_unknown_lists_codes() -> None:
    with pytest.raises(ValueError) as excinfo:
        resolve_market("XLON")

    message = str(excinfo.value)
    assert "XLON" in message
    listed = tuple(
        code.strip() for code in message.split("known codes: ", 1)[1].split(",")
    )
    assert listed == known_codes()
    for code in listed:
        # Every code a refusal advertises must itself resolve; advertising a
        # code the registry refuses is the contradiction #604 pins.
        assert resolve_market(code) in MARKETS.values()


def test_known_codes_is_deterministic_without_fixtures(tmp_path: Path) -> None:
    site = tmp_path / "site"
    shutil.copytree(
        Path(markets.__file__).resolve().parent,
        site / "janus",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTHON")
    }
    env.pop("JANUS_CALENDAR_DIR", None)
    env["PYTHONPATH"] = str(site)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from janus.markets import known_codes; print(known_codes())",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "('XHKG', 'XNYS', 'XSHG')"


def test_known_codes_reads_calendar_dir_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "calendars"
    empty.mkdir()
    monkeypatch.setenv("JANUS_CALENDAR_DIR", str(empty))

    assert known_codes() == ("XHKG", "XNYS", "XSHG")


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
