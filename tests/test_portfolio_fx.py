"""Report-currency valuations for the paper portfolio (#922).

The ledger still records one account currency. ``report_currency`` is a
presentation layer on top of the same replay: cash is converted from the
account currency, each holding is converted from its cut-visible security
master currency (falling back to the account currency when no row exists), and
cross-currency reads use only FX observations visible at that cut. Omitting the
argument, or asking for the account currency itself, keeps the pre-existing
payloads and hashes byte-for-byte unchanged.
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
from janus.data.fx import FxError, FxRateStore
from janus.memory.security_master import Security, SecurityMaster
from janus.memory.store import JanusStore
from janus.portfolio.ledger import PortfolioError, PortfolioLedger

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"
T3 = "2026-03-04T00:00:00+00:00"

CLI_CSV_HEADER = [
    "as_of",
    "cash",
    "nav",
    "high_water_mark",
    "drawdown",
    "unpriced",
    "state_hash",
]
CLI_CSV_REPORT_HEADER = CLI_CSV_HEADER + [
    "report_currency",
    "nav_report",
    "cash_report",
]

runner = CliRunner()


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _open_ledger(tmp_path: Path, *, cash: float = 100_000.0, currency: str = "USD"):
    store = JanusStore(tmp_path / "portfolio.sqlite")
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=_dt(T0), opening_cash=cash, currency=currency)
    return store, ledger


def _security(
    store: JanusStore,
    symbol: str,
    currency: str,
    *,
    valid_from: str = T0,
) -> None:
    SecurityMaster(store).add_security(
        Security(
            id=f"sec-{symbol.lower()}",
            entity_id=symbol,
            symbol=symbol,
            currency=currency,
            valid_from=_dt(valid_from),
        )
    )


def _fill(
    ledger: PortfolioLedger,
    symbol: str,
    *,
    as_of: str = T1,
    quantity: int = 100,
    price: float = 25.0,
) -> None:
    ledger.record_fill(
        "acct",
        as_of=_dt(as_of),
        symbol=symbol,
        side="buy",
        quantity=quantity,
        price=price,
        source="test",
    )


def _mark(
    ledger: PortfolioLedger,
    symbol: str,
    *,
    as_of: str = T2,
    price: float = 30.0,
) -> None:
    ledger.record_mark(
        "acct", as_of=_dt(as_of), symbol=symbol, price=price, source="test"
    )


def _cli(db: Path, *args: str):
    return runner.invoke(app, [*args, "--db", str(db)])


def _seed_cli_db(tmp_path: Path, *, fx: bool = True) -> Path:
    db = tmp_path / "cli.sqlite"
    store = JanusStore(db)
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=_dt(T0), opening_cash=100_000.0, currency="USD")
    _security(store, "AAPL", "USD")
    _fill(ledger, "AAPL")
    _mark(ledger, "AAPL")
    if fx:
        FxRateStore(store).record("USD", "HKD", _dt(T0), 7.80, source="test")
    store.close()
    return db


# --- library API ---------------------------------------------------------


def test_state_converts_cash_and_position_using_cut_visible_rates(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path)
    _security(store, "AAPL", "USD")
    _security(store, "TENCENT", "HKD")
    _fill(ledger, "AAPL", quantity=100, price=25.0)
    _fill(ledger, "TENCENT", quantity=100, price=25.0)
    FxRateStore(store).record("USD", "HKD", _dt(T0), 7.80, source="test")

    raw = ledger.state("acct", as_of=_dt(T1))
    state = ledger.state("acct", as_of=_dt(T1), report_currency="HKD")

    assert state.state_hash == raw.state_hash
    assert state.report_currency == "HKD"
    # Cash is the account currency, converted at the cut rate.
    assert state.cash_report == pytest.approx(95_000.0 * 7.80)
    # AAPL is USD (converted); TENCENT is already HKD (identity).
    assert state.nav_report == pytest.approx(95_000.0 * 7.80 + 2_500.0 * 7.80 + 2_500.0)
    assert state.to_dict()["report_currency"] == "HKD"
    assert state.to_dict()["nav_report"] == state.nav_report
    assert state.to_dict()["cash_report"] == state.cash_report
    assert state.to_dict()["fx_rates"] == [
        {
            "base": "USD",
            "quote": "HKD",
            "rate": 7.80,
            "rate_as_of": T0,
        }
    ]
    assert state.to_dict()["nav"] == raw.nav
    assert state.to_dict()["cash"] == raw.cash


def test_state_fx_rates_are_sorted_and_deduplicated_per_pair(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path, cash=10_000.0)
    for symbol, currency in (
        ("AAA", "USD"),
        ("BBB", "USD"),
        ("CCC", "EUR"),
        ("DDD", "EUR"),
    ):
        _security(store, symbol, currency)
        _fill(ledger, symbol, quantity=1, price=10.0)
    fx = FxRateStore(store)
    fx.record("USD", "HKD", _dt(T0), 7.80, source="test")
    fx.record("EUR", "HKD", _dt(T0), 8.50, source="test")

    state = ledger.state("acct", as_of=_dt(T1), report_currency="HKD")

    assert [(row["base"], row["quote"]) for row in state.fx_rates] == [
        ("EUR", "HKD"),
        ("USD", "HKD"),
    ]
    assert [row["rate"] for row in state.fx_rates] == [8.50, 7.80]
    assert all(row["rate_as_of"] == T0 for row in state.fx_rates)


def test_inverse_rate_is_used_for_the_requested_direction(tmp_path: Path) -> None:
    store, ledger = _open_ledger(tmp_path, cash=10_000.0)
    _security(store, "AAPL", "USD")
    _fill(ledger, "AAPL", quantity=10, price=10.0)
    # Only HKD/USD is stored; USD/HKD must be derived as its inverse.
    FxRateStore(store).record("HKD", "USD", _dt(T0), 0.125, source="test")

    state = ledger.state("acct", as_of=_dt(T1), report_currency="HKD")

    assert state.cash_report == pytest.approx(9_900.0 * 8.0)
    assert state.nav_report == pytest.approx(10_000.0 * 8.0)
    assert len(state.fx_rates) == 1
    entry = state.fx_rates[0]
    assert entry["base"] == "USD"
    assert entry["quote"] == "HKD"
    assert entry["rate"] == pytest.approx(8.0)
    assert entry["rate_as_of"] == T0


def test_state_missing_fx_rate_is_typed_and_names_symbol_and_pair(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path, cash=1_000.0)
    _security(store, "NESN", "EUR")
    _fill(ledger, "NESN", quantity=10, price=10.0)
    FxRateStore(store).record("USD", "HKD", _dt(T0), 7.80, source="test")

    with pytest.raises(FxError) as caught:
        ledger.state("acct", as_of=_dt(T1), report_currency="HKD")

    assert caught.value.code == "fx_rate_missing"
    assert "EUR/HKD" in caught.value.detail
    assert "NESN" in caught.value.detail


def test_fx_rate_after_the_cut_is_not_visible(tmp_path: Path) -> None:
    store, ledger = _open_ledger(tmp_path, cash=10_000.0)
    fx = FxRateStore(store)
    fx.record("USD", "HKD", _dt(T1), 7.75, source="test")
    fx.record("USD", "HKD", _dt(T2), 7.85, source="test")

    with pytest.raises(FxError) as caught:
        ledger.state("acct", as_of=_dt(T0), report_currency="HKD")
    assert caught.value.code == "fx_rate_missing"

    at_t1 = ledger.state("acct", as_of=_dt(T1), report_currency="HKD")
    at_t2 = ledger.state("acct", as_of=_dt(T2), report_currency="HKD")
    assert at_t1.cash_report == pytest.approx(10_000.0 * 7.75)
    assert at_t2.cash_report == pytest.approx(10_000.0 * 7.85)


def test_security_currency_is_point_in_time_and_missing_row_falls_back(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path)
    # The security row only becomes visible at T2. At T1 the symbol has no row,
    # so its USD fill falls back to the account currency.
    _security(store, "SHOP", "HKD", valid_from=T2)
    _fill(ledger, "SHOP", as_of=T1, quantity=100, price=25.0)
    FxRateStore(store).record("USD", "HKD", _dt(T0), 7.80, source="test")

    payload = ledger.history("acct", as_of=_dt(T2), report_currency="HKD")
    points = {point["as_of"]: point for point in payload["points"]}

    assert points[T0]["nav_report"] == pytest.approx(100_000.0 * 7.80)
    # T1: fallback USD, so the 2500 position is converted as USD.
    assert points[T1]["nav_report"] == pytest.approx(100_000.0 * 7.80)
    # T2: the HKD security row is visible, so the 2500 position is already HKD.
    assert points[T2]["nav_report"] == pytest.approx(97_500.0 * 7.80 + 2_500.0)


def test_history_uses_each_cut_rate_and_hashes_the_actual_points(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path)
    _security(store, "AAPL", "USD")
    _fill(ledger, "AAPL", as_of=T1, quantity=100, price=25.0)
    _mark(ledger, "AAPL", as_of=T2, price=30.0)
    fx = FxRateStore(store)
    fx.record("USD", "HKD", _dt(T0), 7.70, source="test")
    fx.record("USD", "HKD", _dt(T1), 7.75, source="test")
    fx.record("USD", "HKD", _dt(T2), 7.85, source="test")

    default = ledger.history("acct", as_of=_dt(T2))
    payload = ledger.history("acct", as_of=_dt(T2), report_currency="HKD")

    assert payload["report_currency"] == "HKD"
    assert payload["currency"] == "USD"
    assert [point["as_of"] for point in payload["points"]] == [T0, T1, T2]
    assert [point["cash_report"] for point in payload["points"]] == [
        pytest.approx(100_000.0 * 7.70),
        pytest.approx(97_500.0 * 7.75),
        pytest.approx(97_500.0 * 7.85),
    ]
    assert [point["nav_report"] for point in payload["points"]] == [
        pytest.approx(100_000.0 * 7.70),
        pytest.approx(100_000.0 * 7.75),
        pytest.approx(100_500.0 * 7.85),
    ]
    for point, old_point in zip(payload["points"], default["points"]):
        assert point["state_hash"] == old_point["state_hash"]
        assert point["nav"] == old_point["nav"]
        assert point["cash"] == old_point["cash"]
        assert "nav_report" not in old_point
    assert [(row["rate_as_of"], row["rate"]) for row in payload["fx_rates"]] == [
        (T0, 7.70),
        (T1, 7.75),
        (T2, 7.85),
    ]
    canonical = json.dumps(
        payload["points"], sort_keys=True, separators=(",", ":")
    )
    assert payload["history_hash"] == hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()
    assert payload["history_hash"] != default["history_hash"]


def test_default_and_same_currency_outputs_and_hashes_are_unchanged(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path)
    _security(store, "AAPL", "USD")
    _fill(ledger, "AAPL")
    _mark(ledger, "AAPL")

    plain = ledger.state("acct", as_of=_dt(T2))
    same = ledger.state("acct", as_of=_dt(T2), report_currency="USD")
    assert same.to_dict() == plain.to_dict()
    assert same.state_hash == plain.state_hash
    assert "report_currency" not in plain.to_dict()

    plain_history = ledger.history("acct", as_of=_dt(T2))
    same_history = ledger.history("acct", as_of=_dt(T2), report_currency="USD")
    assert same_history == plain_history
    assert "report_currency" not in plain_history
    assert "fx_rates" not in plain_history
    assert all("nav_report" not in point for point in plain_history["points"])


def test_same_currency_needs_no_fx_row(tmp_path: Path) -> None:
    store, ledger = _open_ledger(tmp_path)
    _security(store, "AAPL", "USD")
    _fill(ledger, "AAPL")
    # No FX rows exist at all.
    state = ledger.state("acct", as_of=_dt(T1), report_currency="USD")
    assert state.nav_report is None
    assert state.fx_rates == []


def test_invalid_report_and_security_currencies_raise_typed_errors(
    tmp_path: Path,
) -> None:
    store, ledger = _open_ledger(tmp_path)
    FxRateStore(store).record("USD", "HKD", _dt(T0), 7.80, source="test")

    with pytest.raises(FxError) as caught:
        ledger.state("acct", as_of=_dt(T1), report_currency="usd")
    assert caught.value.code == "fx_code_invalid"
    assert "usd" in caught.value.detail

    _security(store, "BAD", "usd")
    _fill(ledger, "BAD", quantity=1, price=10.0)
    with pytest.raises(FxError) as caught_holding:
        ledger.state("acct", as_of=_dt(T1), report_currency="HKD")
    assert caught_holding.value.code == "fx_code_invalid"
    assert "BAD" in caught_holding.value.detail
    assert "usd" in caught_holding.value.detail


def test_unconvertible_amount_is_a_typed_error(tmp_path: Path) -> None:
    store, ledger = _open_ledger(tmp_path, cash=1_000.0)
    FxRateStore(store).record("USD", "HKD", _dt(T0), 1e308, source="test")

    with pytest.raises(FxError) as caught:
        ledger.state("acct", as_of=_dt(T1), report_currency="HKD")

    assert caught.value.code == "fx_amount_invalid"
    assert "cash" in caught.value.detail


def test_library_naive_cut_is_rejected_with_report_currency(
    tmp_path: Path,
) -> None:
    _, ledger = _open_ledger(tmp_path)
    with pytest.raises(PortfolioError, match="timezone-aware"):
        ledger.state(
            "acct",
            as_of=datetime(2026, 3, 2, 0, 0),
            report_currency="HKD",
        )
    with pytest.raises(PortfolioError, match="timezone-aware"):
        ledger.history(
            "acct",
            as_of=datetime(2026, 3, 2, 0, 0),
            report_currency="HKD",
        )


# --- CLI -----------------------------------------------------------------


def test_cli_show_report_currency_json_and_text(tmp_path: Path) -> None:
    db = _seed_cli_db(tmp_path)
    plain = _cli(db, "portfolio", "show", "acct", "--as-of", T2, "--json")
    assert plain.exit_code == 0, plain.output
    showed = _cli(
        db,
        "portfolio",
        "show",
        "acct",
        "--as-of",
        T2,
        "--report-currency",
        "HKD",
        "--json",
    )
    assert showed.exit_code == 0, showed.output
    payload = json.loads(showed.output)
    assert payload["report_currency"] == "HKD"
    assert payload["cash_report"] == pytest.approx(97_500.0 * 7.80)
    assert payload["nav_report"] == pytest.approx(100_500.0 * 7.80)
    assert payload["state_hash"] == json.loads(plain.output)["state_hash"]
    assert payload["fx_rates"] == [
        {"base": "USD", "quote": "HKD", "rate": 7.80, "rate_as_of": T0}
    ]

    text = _cli(
        db, "portfolio", "show", "acct", "--as-of", T2, "--report-currency", "HKD"
    )
    assert text.exit_code == 0, text.output
    assert "report_currency=HKD" in text.output
    assert "nav_report=" in text.output
    assert "783900.000000" in text.output


def test_cli_show_and_history_default_outputs_are_byte_identical(
    tmp_path: Path,
) -> None:
    db = _seed_cli_db(tmp_path)
    for args in (
        ("portfolio", "show", "acct", "--as-of", T2),
        ("portfolio", "show", "acct", "--as-of", T2, "--json"),
        ("portfolio", "history", "acct", "--as-of", T2),
        ("portfolio", "history", "acct", "--as-of", T2, "--json"),
        ("portfolio", "history", "acct", "--as-of", T2, "--csv"),
    ):
        plain = _cli(db, *args)
        same = _cli(db, *args, "--report-currency", "USD")
        assert plain.exit_code == 0, plain.output
        assert same.exit_code == 0, same.output
        assert same.output == plain.output
        assert same.stdout_bytes == plain.stdout_bytes


def test_cli_history_report_currency_json_text_and_csv(tmp_path: Path) -> None:
    db = _seed_cli_db(tmp_path)
    default = json.loads(
        _cli(db, "portfolio", "history", "acct", "--as-of", T2, "--json").output
    )
    result = _cli(
        db,
        "portfolio",
        "history",
        "acct",
        "--as-of",
        T2,
        "--report-currency",
        "HKD",
        "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["report_currency"] == "HKD"
    assert payload["fx_rates"] == [
        {"base": "USD", "quote": "HKD", "rate": 7.80, "rate_as_of": T0}
    ]
    assert [point["as_of"] for point in payload["points"]] == [T0, T1, T2]
    for point, old in zip(payload["points"], default["points"]):
        assert point["state_hash"] == old["state_hash"]
        assert "nav_report" in point
        assert "cash_report" in point
    assert payload["history_hash"] != default["history_hash"]
    canonical = json.dumps(
        payload["points"], sort_keys=True, separators=(",", ":")
    )
    assert payload["history_hash"] == hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()

    text = _cli(
        db, "portfolio", "history", "acct", "--as-of", T2, "--report-currency", "HKD"
    )
    assert text.exit_code == 0, text.output
    assert "report_currency=HKD" in text.output
    assert "nav_report=" in text.output

    csv_result = _cli(
        db,
        "portfolio",
        "history",
        "acct",
        "--as-of",
        T2,
        "--report-currency",
        "HKD",
        "--csv",
    )
    assert csv_result.exit_code == 0, csv_result.output
    rows = list(csv.reader(io.StringIO(csv_result.output)))
    assert rows[0] == CLI_CSV_REPORT_HEADER
    assert len(rows) == 4
    for row, point in zip(rows[1:], payload["points"]):
        assert row[0] == point["as_of"]
        assert row[7] == "HKD"
        assert float(row[8]) == pytest.approx(point["nav_report"])
        assert float(row[9]) == pytest.approx(point["cash_report"])


def test_cli_missing_fx_rate_exits_three_naming_symbol_and_pair(
    tmp_path: Path,
) -> None:
    db = tmp_path / "missing.sqlite"
    store = JanusStore(db)
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=_dt(T0), opening_cash=1_000.0, currency="USD")
    _security(store, "NESN", "EUR")
    _fill(ledger, "NESN", quantity=10, price=10.0)
    FxRateStore(store).record("USD", "HKD", _dt(T0), 7.80, source="test")
    store.close()

    for command in ("show", "history"):
        result = _cli(
            db,
            "portfolio",
            command,
            "acct",
            "--as-of",
            T1,
            "--report-currency",
            "HKD",
        )
        assert result.exit_code == 3, result.output
        assert "fx_rate_missing" in result.output
        assert "EUR/HKD" in result.output
        assert "NESN" in result.output
        assert "Traceback" not in result.output


def test_cli_invalid_report_currency_exits_three(tmp_path: Path) -> None:
    db = _seed_cli_db(tmp_path)
    result = _cli(
        db, "portfolio", "show", "acct", "--as-of", T2, "--report-currency", "usd"
    )
    assert result.exit_code == 3, result.output
    assert "fx_code_invalid" in result.output
    assert "usd" in result.output
    assert "Traceback" not in result.output


def test_cli_naive_as_of_with_report_currency_exits_two(tmp_path: Path) -> None:
    db = _seed_cli_db(tmp_path)
    for command in ("show", "history"):
        result = _cli(
            db,
            "portfolio",
            command,
            "acct",
            "--as-of",
            "2026-03-03T00:00:00",
            "--report-currency",
            "HKD",
        )
        assert result.exit_code == 2, result.output
        assert "timezone" in result.output
