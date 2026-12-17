"""NAV history export at explicit ledger cuts (#913).

The cut list is the distinct ``portfolio_event.as_of`` timestamps at or before
the terminal ``as_of``, plus ``as_of`` itself; every point is a replay of
``state()`` so no second valuation arithmetic exists. Nothing steps by calendar
days, later events never change an earlier export, and ``history_hash`` is the
SHA-256 of the canonical JSON of ``points`` only.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.store import JanusStore
from janus.portfolio.ledger import (
    PortfolioError,
    PortfolioLedger,
    PortfolioNotFound,
)

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"
T3 = "2026-03-04T00:00:00+00:00"

CSV_HEADER = [
    "as_of",
    "cash",
    "nav",
    "high_water_mark",
    "drawdown",
    "unpriced",
    "state_hash",
]

runner = CliRunner()


def _run(tmp_path: Path, *args: str):
    return runner.invoke(
        app, [*args, "--db", str(tmp_path / "portfolio.sqlite")]
    )


def _init(tmp_path: Path) -> None:
    result = _run(
        tmp_path, "portfolio", "init", "acct", "--cash", "100000", "--as-of", T0
    )
    assert result.exit_code == 0, result.output


def _fill(tmp_path: Path, as_of: str, qty: int = 100, price: str = "25") -> None:
    result = _run(
        tmp_path,
        "portfolio", "fill", "acct", "AAPL", "buy", str(qty),
        "--price", price, "--source", "test", "--as-of", as_of,
    )
    assert result.exit_code == 0, result.output


def _mark(tmp_path: Path, as_of: str, price: str = "30") -> None:
    result = _run(
        tmp_path,
        "portfolio", "mark", "acct", "AAPL",
        "--price", price, "--source", "test", "--as-of", as_of,
    )
    assert result.exit_code == 0, result.output


def _history(tmp_path: Path, as_of: str, *extra: str):
    return _run(
        tmp_path, "portfolio", "history", "acct", "--as-of", as_of, *extra
    )


@pytest.fixture
def account(tmp_path: Path) -> Path:
    _init(tmp_path)
    return tmp_path


def _state(tmp_path: Path, as_of: str) -> dict:
    result = _run(tmp_path, "portfolio", "show", "acct", "--as-of", as_of, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


# --- library API ---------------------------------------------------------


def test_init_only_account_exports_one_terminal_point(tmp_path: Path) -> None:
    store = JanusStore(str(tmp_path / "ledger.sqlite"))
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=T0, opening_cash=1234.0, currency="USD")
    payload = ledger.history("acct", as_of=T0)
    assert payload["account_id"] == "acct"
    assert payload["currency"] == "USD"
    assert payload["as_of"] == T0
    assert len(payload["points"]) == 1
    point = payload["points"][0]
    assert point["as_of"] == T0
    assert point["nav"] == 1234.0
    assert point["cash"] == 1234.0
    assert point["unpriced"] == []
    assert point["state_hash"] == ledger.state("acct", as_of=T0).state_hash
    assert len(point["state_hash"]) == 64


def test_points_follow_event_cuts_and_match_state_hashes(
    account: Path,
) -> None:
    _fill(account, T1)
    _mark(account, T2)
    _fill(account, T3, qty=50, price="90")
    payload = json.loads(_history(account, T3, "--json").output)
    assert [point["as_of"] for point in payload["points"]] == [T0, T1, T2, T3]
    for point in payload["points"]:
        state = _state(account, point["as_of"])
        assert point["state_hash"] == state["state_hash"]
        for field in ("nav", "cash", "high_water_mark", "drawdown", "unpriced"):
            assert point[field] == state[field]
    assert payload["currency"] == "USD"


def test_unpriced_appears_before_mark_and_disappears_after(
    account: Path,
) -> None:
    _fill(account, T1)
    _mark(account, T2)
    payload = json.loads(_history(account, T2, "--json").output)
    points = {point["as_of"]: point for point in payload["points"]}
    assert points[T0]["unpriced"] == []
    assert points[T1]["unpriced"] == ["AAPL"]
    assert points[T1]["nav"] == 100000.0
    assert points[T2]["unpriced"] == []
    assert points[T2]["nav"] == pytest.approx(100500.0)


def test_terminal_cut_equal_to_last_event_is_not_repeated(
    account: Path,
) -> None:
    _fill(account, T1)
    _mark(account, T2)
    at_event = json.loads(_history(account, T2, "--json").output)
    assert [point["as_of"] for point in at_event["points"]] == [T0, T1, T2]
    # A terminal cut between events adds exactly one point.
    between = json.loads(
        _history(account, "2026-03-03T12:00:00+00:00", "--json").output
    )
    assert [point["as_of"] for point in between["points"]] == [
        T0,
        T1,
        T2,
        "2026-03-03T12:00:00+00:00",
    ]
    assert between["points"][-1]["nav"] == between["points"][-2]["nav"]
    assert between["points"][-1]["cash"] == between["points"][-2]["cash"]


def test_history_ignores_events_after_its_as_of(account: Path) -> None:
    _fill(account, T1)
    before_json = _history(account, T1, "--json").output
    before_csv = _history(account, T1, "--csv").output
    _mark(account, T2)
    _fill(account, T3, qty=50, price="90")
    assert _history(account, T1, "--json").output == before_json
    assert _history(account, T1, "--csv").output == before_csv


def test_repeated_calls_are_byte_identical(account: Path) -> None:
    _fill(account, T1)
    _mark(account, T2)
    first = _history(account, T3, "--json").output
    second = _history(account, T3, "--json").output
    assert first == second


def test_history_hash_recomputes_from_points_alone(account: Path) -> None:
    _fill(account, T1)
    _mark(account, T2)
    payload = json.loads(_history(account, T3, "--json").output)
    canonical = json.dumps(
        payload["points"], sort_keys=True, separators=(",", ":")
    )
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert payload["history_hash"] == expected
    assert len(expected) == 64


def test_library_rejects_naive_as_of_and_unknown_account(tmp_path: Path) -> None:
    store = JanusStore(str(tmp_path / "ledger.sqlite"))
    ledger = PortfolioLedger(store)
    with pytest.raises(PortfolioNotFound):
        ledger.history("missing", as_of=datetime.fromisoformat(T0))
    ledger.open_account("acct", as_of=T0, opening_cash=100.0)
    with pytest.raises(PortfolioError, match="timezone-aware"):
        ledger.history("acct", as_of=datetime(2026, 3, 2, 0, 0))
    with pytest.raises(PortfolioError, match="precedes account opening"):
        ledger.history("acct", as_of=datetime.fromisoformat("2026-02-01T00:00:00+00:00"))


# --- CLI -----------------------------------------------------------------


def test_csv_header_rows_unpriced_join_and_no_trailing_blank(
    account: Path,
) -> None:
    _fill(account, T1)
    _mark(account, T2)
    result = _history(account, T3, "--csv")
    assert result.exit_code == 0, result.output
    output = result.output
    # RFC4180 line endings on the wire; no trailing blank line.
    raw = result.stdout_bytes
    assert raw.endswith(b"\r\n")
    assert not raw.endswith(b"\r\n\r\n")
    assert raw.count(b"\r\n") == 5
    rows = list(csv.reader(io.StringIO(output)))
    assert rows[0] == CSV_HEADER
    assert len(rows) == 5
    assert [row[0] for row in rows[1:]] == [T0, T1, T2, T3]
    # T1: filled but not marked yet -> unpriced AAPL.
    assert rows[2][5] == "AAPL"
    # T2 onward: marked -> empty string, not omitted.
    assert rows[3][5] == ""
    assert rows[4][5] == ""
    payload = json.loads(_history(account, T3, "--json").output)
    for row, point in zip(rows[1:], payload["points"]):
        assert row[6] == point["state_hash"]
        assert float(row[1]) == point["cash"]
        assert float(row[2]) == point["nav"]
        assert float(row[3]) == point["high_water_mark"]
        assert float(row[4]) == point["drawdown"]


def test_text_mode_has_one_line_per_point_with_as_of_and_nav(
    account: Path,
) -> None:
    _fill(account, T1)
    result = _history(account, T1)
    assert result.exit_code == 0, result.output
    lines = result.output.strip().splitlines()
    payload = json.loads(_history(account, T1, "--json").output)
    assert len(lines) == len(payload["points"]) == 2
    for line, point in zip(lines, payload["points"]):
        assert point["as_of"] in line
        assert "nav=" in line
        assert str(point["nav"]) in line


def test_json_and_csv_together_exit_two(account: Path) -> None:
    result = _history(account, T1, "--json", "--csv")
    assert result.exit_code == 2, result.output


def test_naive_as_of_exits_two(account: Path) -> None:
    result = _history(account, "2026-03-02T00:00:00")
    assert result.exit_code == 2, result.output


def test_unknown_account_exits_three(tmp_path: Path) -> None:
    _init(tmp_path)
    result = _run(
        tmp_path, "portfolio", "history", "missing", "--as-of", T1, "--json"
    )
    assert result.exit_code == 3, result.output
    assert "unknown portfolio account" in result.output
