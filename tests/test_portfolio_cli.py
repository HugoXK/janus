from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from janus.cli import app

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"
T3 = "2026-03-04T00:00:00+00:00"

runner = CliRunner()


def _run(tmp_path, *args):
    return runner.invoke(app, [*args, "--db", str(tmp_path / "portfolio.sqlite")])


def _init(tmp_path):
    return _run(tmp_path, "portfolio", "init", "acct", "--cash", "100000", "--as-of", T0)


@pytest.fixture
def account(tmp_path):
    result = _init(tmp_path)
    assert result.exit_code == 0, result.output
    return tmp_path


def _show(tmp_path, as_of=T2):
    result = _run(tmp_path, "portfolio", "show", "acct", "--as-of", as_of, "--json")
    assert result.exit_code == 0, result.output
    return result.output


def test_init_and_show_round_trip(account) -> None:
    payload = json.loads(_show(account))
    assert payload["account_id"] == "acct"
    assert payload["cash"] == pytest.approx(100_000.0)
    assert payload["nav"] == pytest.approx(100_000.0)
    assert payload["positions"] == {}
    assert len(payload["state_hash"]) == 64


def test_fill_and_mark_are_visible_at_their_as_of(account) -> None:
    assert _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    ).exit_code == 0
    assert _run(
        account,
        "portfolio", "mark", "acct", "AAPL",
        "--price", "30", "--source", "test", "--as-of", T2,
    ).exit_code == 0
    payload = json.loads(_show(account))
    assert payload["positions"]["AAPL"]["quantity"] == 100
    assert payload["positions"]["AAPL"]["priced"] is True
    assert payload["nav"] == pytest.approx(100_500.0)


def test_show_is_invariant_to_later_events(account) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    before = _show(account, as_of=T1)
    _run(
        account,
        "portfolio", "mark", "acct", "AAPL",
        "--price", "90", "--source", "test", "--as-of", T2,
    )
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "50",
        "--price", "90", "--source", "test", "--as-of", T3,
    )
    assert _show(account, as_of=T1) == before


def test_same_as_of_twice_has_the_same_state_hash(account) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    first = json.loads(_show(account, as_of=T1))["state_hash"]
    second = json.loads(_show(account, as_of=T1))["state_hash"]
    assert first == second


def test_show_json_carries_no_paths_or_clock(account) -> None:
    output = _show(account)
    payload = json.loads(output)
    assert set(payload) == {
        "account_id",
        "as_of",
        "cash",
        "currency",
        "drawdown",
        "high_water_mark",
        "nav",
        "positions",
        "state_hash",
        "unpriced",
        "weights",
    }
    assert str(account) not in output


def test_naive_timestamp_is_a_usage_error(account) -> None:
    result = _run(account, "portfolio", "show", "acct", "--as-of", "2026-03-02T00:00:00")
    assert result.exit_code == 2
    assert "timezone" in result.output


def test_missing_as_of_is_a_usage_error(account) -> None:
    result = _run(account, "portfolio", "show", "acct")
    assert result.exit_code == 2


def test_unknown_account_is_a_data_error(account) -> None:
    result = _run(account, "portfolio", "show", "nope", "--as-of", T1)
    assert result.exit_code == 3
    assert "unknown portfolio account" in result.output


def test_duplicate_account_is_a_state_error(account) -> None:
    result = _init(account)
    assert result.exit_code == 3
    assert "already exists" in result.output


def test_oversell_is_a_state_error(account) -> None:
    result = _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "sell", "1",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    assert result.exit_code == 3
    assert "long-only" in result.output


def test_size_is_pure_and_strictly_reproducible() -> None:
    args = [
        "portfolio", "size",
        "--equity", "100000", "--probability", "0.6", "--price", "25",
        "--payoff-ratio", "2", "--budget-weight", "0.2", "--max-weight", "0.25",
        "--json",
    ]
    first = runner.invoke(app, args)
    second = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    assert first.output == second.output
    payload = json.loads(first.output)
    assert payload["shares"] == 800
    assert payload["target_weight"] == pytest.approx(0.2)
    assert payload["payoff_ratio"] == pytest.approx(2.0)


def test_size_rejects_bad_probability_as_usage_error() -> None:
    result = runner.invoke(
        app,
        [
            "portfolio", "size", "--equity", "100000", "--probability", "1.5",
            "--price", "25", "--payoff-ratio", "2", "--budget-weight", "0.2",
            "--max-weight", "0.25",
        ],
    )
    assert result.exit_code == 2
    assert "probability" in result.output


def test_rebalance_prints_a_plan(account, tmp_path) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    targets = tmp_path / "targets.json"
    prices = tmp_path / "prices.json"
    targets.write_text(json.dumps({"AAPL": 0.5, "MSFT": 0.5}), encoding="utf-8")
    prices.write_text(json.dumps({"AAPL": 30.0, "MSFT": 40.0}), encoding="utf-8")
    result = _run(
        account,
        "portfolio", "rebalance", "acct", "--targets", str(targets),
        "--prices", str(prices), "--as-of", T2, "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [order["symbol"] for order in payload["orders"]] == ["AAPL", "MSFT"]
    assert len(payload["plan_hash"]) == 64


def test_rebalance_rejects_a_malformed_target_file(account, tmp_path) -> None:
    targets = tmp_path / "targets.json"
    prices = tmp_path / "prices.json"
    targets.write_text("[]", encoding="utf-8")
    prices.write_text("{}", encoding="utf-8")
    result = _run(
        account,
        "portfolio", "rebalance", "acct", "--targets", str(targets),
        "--prices", str(prices), "--as-of", T2,
    )
    assert result.exit_code == 2


def _limits_file(tmp_path, **overrides) -> str:
    payload = {
        "max_position_weight": 0.4,
        "max_sector_weight": 0.6,
        "max_gross_exposure": 0.95,
        "max_drawdown": 0.2,
        "min_cash_weight": 0.05,
        "sector_of": {"AAPL": "tech", "MSFT": "tech"},
    }
    payload.update(overrides)
    path = tmp_path / "limits.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_check_passes_a_healthy_book(account, tmp_path) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    result = _run(
        account,
        "portfolio", "check", "acct", "--limits", _limits_file(tmp_path),
        "--as-of", T2, "--json",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["failures"] == []


def test_check_fails_a_breach_with_exit_one(account, tmp_path) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    _run(
        account,
        "portfolio", "mark", "acct", "AAPL",
        "--price", "1000", "--source", "test", "--as-of", T2,
    )
    result = _run(
        account,
        "portfolio", "check", "acct",
        "--limits", _limits_file(tmp_path, max_position_weight=0.5),
        "--as-of", T2,
    )
    assert result.exit_code == 1
    assert "max_position_weight" in result.output


def test_check_needs_a_sector_for_every_holding(account, tmp_path) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    result = _run(
        account,
        "portfolio", "check", "acct",
        "--limits", _limits_file(tmp_path, sector_of={}),
        "--as-of", T2,
    )
    assert result.exit_code == 3
    assert "AAPL" in result.output


def test_check_accepts_a_sector_file_override(account, tmp_path) -> None:
    _run(
        account,
        "portfolio", "fill", "acct", "AAPL", "buy", "100",
        "--price", "25", "--source", "test", "--as-of", T1,
    )
    sectors = tmp_path / "sectors.json"
    sectors.write_text(json.dumps({"AAPL": "tech"}), encoding="utf-8")
    result = _run(
        account,
        "portfolio", "check", "acct",
        "--limits", _limits_file(tmp_path, sector_of={}),
        "--sectors", str(sectors), "--as-of", T2,
    )
    assert result.exit_code == 0, result.output


def test_check_rejects_a_limits_file_missing_fields(account, tmp_path) -> None:
    path = tmp_path / "limits.json"
    path.write_text(json.dumps({"max_drawdown": 0.2}), encoding="utf-8")
    result = _run(account, "portfolio", "check", "acct", "--limits", str(path), "--as-of", T2)
    assert result.exit_code == 2
    assert "max_position_weight" in result.output
