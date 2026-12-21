from __future__ import annotations

import hashlib
import json
import re

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.store import JanusStore
from janus.portfolio.ledger import PortfolioLedger
from janus.portfolio.rebalance import (
    RebalanceError,
    plan_rebalance,
)

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"
DEFAULT_HASH = "b53540c84101104966333ed6bbe6c97d0fe427c060fa550b7f3802dc0b897921"
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and the rich highlighter
    splits option names into separately styled runs."""
    return _ANSI.sub("", text)


@pytest.fixture
def state(tmp_path):
    """100k cash, 100 AAPL at a 30.0 mark -> nav 100_000, AAPL weight 0.03."""

    store = JanusStore(tmp_path / "rebalance.sqlite")
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=T0, opening_cash=100_000.0)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=100, price=30.0, source="t"
    )
    result = ledger.state("acct", as_of=T2)
    yield result
    store.close()


def test_orders_are_sorted_and_hand_computable(state) -> None:
    plan = plan_rebalance(
        state,
        {"AAPL": 0.5, "MSFT": 0.5},
        prices={"AAPL": 30.0, "MSFT": 40.0},
    )
    assert [order.symbol for order in plan.orders] == ["AAPL", "MSFT"]
    # AAPL: 0.03 -> 0.50 = +0.47 * 100_000 = 47_000 -> 1566 shares @30
    aapl = plan.orders[0]
    assert aapl.side == "buy"
    assert aapl.quantity == 1566
    assert aapl.notional == pytest.approx(46_980.0)
    # MSFT: 0.50 * 100_000 = 50_000 -> 1250 shares @40
    msft = plan.orders[1]
    assert msft.quantity == 1250
    assert plan.truncated is False
    assert plan.skipped == ()
    assert plan.turnover == pytest.approx((46_980.0 + 50_000.0) / 100_000.0)


def test_target_weights_are_normalised(state) -> None:
    plan = plan_rebalance(
        state, {"AAPL": 1.0, "MSFT": 1.0}, prices={"AAPL": 30.0, "MSFT": 40.0}
    )
    assert plan.orders[0].delta_weight == pytest.approx(0.47)
    assert plan.orders[1].delta_weight == pytest.approx(0.5)


def test_a_zero_target_sells_only_the_holding(state) -> None:
    plan = plan_rebalance(
        state,
        {"MSFT": 1.0},
        prices={"AAPL": 30.0, "MSFT": 40.0},
    )
    aapl = plan.orders[0]
    assert aapl.side == "sell"
    assert aapl.quantity == 100
    assert aapl.notional == pytest.approx(3_000.0)


def test_a_sell_is_capped_at_the_holding_even_if_the_delta_is_bigger(tmp_path) -> None:
    store = JanusStore(tmp_path / "small.sqlite")
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=T0, opening_cash=100.0)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=10, price=1.0, source="t"
    )
    state = ledger.state("acct", as_of=T1)
    plan = plan_rebalance(state, {"MSFT": 1.0}, prices={"AAPL": 0.5, "MSFT": 1.0})
    aapl = plan.orders[0]
    assert aapl.side == "sell"
    assert aapl.quantity == 10
    store.close()


def test_dust_is_skipped_below_min_notional(state) -> None:
    plan = plan_rebalance(
        state,
        {"AAPL": 0.12},
        prices={"AAPL": 30.0},
        min_trade_notional=200_000.0,
    )
    assert plan.orders == ()
    assert plan.skipped[0].symbol == "AAPL"
    assert plan.skipped[0].reason == "below_min_notional"


def test_missing_price_names_the_symbol(state) -> None:
    with pytest.raises(RebalanceError, match="MSFT"):
        plan_rebalance(state, {"AAPL": 0.5, "MSFT": 0.5}, prices={"AAPL": 30.0})


def test_unknown_sell_without_holding_is_skipped(state) -> None:
    plan = plan_rebalance(
        state, {"AAPL": 0.5, "MSFT": 0.5}, prices={"AAPL": 30.0, "MSFT": 40.0}
    )
    assert all(order.side == "buy" for order in plan.orders)


def test_max_turnover_drops_the_smallest_deviation_first(state) -> None:
    # normalised deltas: AAPL +0.4245, MSFT +0.4545, GOOG +0.0909; cap 0.60
    # drops GOOG (smallest) then AAPL, leaving MSFT at 0.4545.
    plan = plan_rebalance(
        state,
        {"AAPL": 0.5, "MSFT": 0.5, "GOOG": 0.1},
        prices={"AAPL": 30.0, "MSFT": 40.0, "GOOG": 100.0},
        max_turnover=0.6,
    )
    assert plan.truncated is True
    assert [order.symbol for order in plan.orders] == ["MSFT"]
    reasons = {item.symbol: item.reason for item in plan.skipped}
    assert reasons["GOOG"] == "max_turnover"
    assert reasons["AAPL"] == "max_turnover"
    assert plan.turnover <= 0.6


def test_max_turnover_under_the_cap_does_not_truncate(state) -> None:
    plan = plan_rebalance(
        state, {"AAPL": 0.5}, prices={"AAPL": 30.0}, max_turnover=5.0
    )
    assert plan.truncated is False
    assert plan.skipped == ()


def test_same_input_twice_has_the_same_plan_hash(state) -> None:
    args = (
        {"AAPL": 0.5, "MSFT": 0.5},
        {"AAPL": 30.0, "MSFT": 40.0},
    )
    first = plan_rebalance(state, args[0], prices=args[1])
    second = plan_rebalance(state, args[0], prices=args[1])
    assert first.plan_hash == second.plan_hash
    assert json.dumps(first.to_dict(), sort_keys=True) == json.dumps(
        second.to_dict(), sort_keys=True
    )


def test_to_dict_shape(state) -> None:
    plan = plan_rebalance(
        state, {"AAPL": 0.5, "MSFT": 0.5}, prices={"AAPL": 30.0, "MSFT": 40.0}
    )
    payload = plan.to_dict()
    assert set(payload) == {"orders", "skipped", "turnover", "truncated", "plan_hash"}
    assert payload["orders"][0]["side"] == "buy"
    assert len(payload["plan_hash"]) == 64


@pytest.mark.parametrize(
    ("targets", "prices", "message"),
    [
        ({}, {"A": 1.0}, "non-empty"),
        ({"A": -0.1}, {"A": 1.0}, "non-negative"),
        ({"A": 0.0}, {"A": 1.0}, "positive weight"),
        ({"A": 1.0}, {"A": 0.0}, "positive"),
    ],
)
def test_invalid_inputs_are_refused(state, targets, prices, message) -> None:
    with pytest.raises(RebalanceError, match=message):
        plan_rebalance(state, targets, prices=prices)



def _recomputed_hash(payload: dict) -> str:
    body = {k: v for k, v in payload.items() if k != "plan_hash"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _rebalance_cli(db, tmp_path, *extra, as_of=T2):
    targets, prices = tmp_path / "targets.json", tmp_path / "prices.json"
    targets.write_text(json.dumps({"AAPL": 0.5, "MSFT": 0.5}), encoding="utf-8")
    prices.write_text(json.dumps({"AAPL": 30.0, "MSFT": 40.0}), encoding="utf-8")
    args = ["portfolio", "rebalance", "acct", "--targets", str(targets),
            "--prices", str(prices), "--as-of", as_of, "--db", str(db), *extra]
    return runner.invoke(app, args)


@pytest.fixture
def cli_db(tmp_path):
    db = tmp_path / "cli.sqlite"
    store = JanusStore(db)
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=T0, opening_cash=100_000.0)
    ledger.record_fill("acct", as_of=T1, symbol="AAPL", side="buy", quantity=100, price=30.0, source="t")
    store.close()
    return db


def test_default_cost_is_byte_identical_to_pre_cost_plan(state) -> None:
    prices = {"AAPL": 30.0, "MSFT": 40.0}
    plans = [
        plan_rebalance(state, {"AAPL": 0.5, "MSFT": 0.5}, prices=prices),
        plan_rebalance(state, {"AAPL": 0.5, "MSFT": 0.5}, prices=prices, cost_bps=0.0),
    ]
    expected = ('{"orders":[{"delta_weight":0.47,"notional":46980.0,"quantity":1566,'
                '"side":"buy","symbol":"AAPL"},{"delta_weight":0.5,"notional":50000.0,'
                '"quantity":1250,"side":"buy","symbol":"MSFT"}],"plan_hash":"'
                + DEFAULT_HASH + '","skipped":[],"truncated":false,"turnover":0.9698}')
    for plan in plans:
        assert (plan.cost_bps, plan.estimated_cost) == (0.0, 0.0)
        assert plan.plan_hash == DEFAULT_HASH
        payload = plan.to_dict()
        assert "cost_bps" not in payload and "estimated_cost" not in payload
        assert json.dumps(payload, sort_keys=True, separators=(",", ":")) == expected


def test_ten_bps_prices_final_orders_and_hash(state) -> None:
    args = (state, {"AAPL": 0.5, "MSFT": 0.5})
    kw = {"prices": {"AAPL": 30.0, "MSFT": 40.0}}
    plan = plan_rebalance(*args, cost_bps=10.0, **kw)
    assert plan.estimated_cost == 96.98  # 46.98 + 50.0
    payload = plan.to_dict()
    assert (payload["cost_bps"], payload["estimated_cost"]) == (10.0, 96.98)
    assert plan.plan_hash == _recomputed_hash(payload)
    changed = plan_rebalance(*args, cost_bps=20.0, **kw)
    assert changed.estimated_cost == 193.96
    assert changed.plan_hash != plan.plan_hash
    assert changed.plan_hash == _recomputed_hash(changed.to_dict())


def test_cost_uses_only_orders_left_after_turnover_truncation(state) -> None:
    plan = plan_rebalance(
        state, {"AAPL": 0.5, "MSFT": 0.5, "GOOG": 0.1},
        prices={"AAPL": 30.0, "MSFT": 40.0, "GOOG": 100.0},
        max_turnover=0.6, cost_bps=10.0,
    )
    assert [order.symbol for order in plan.orders] == ["MSFT"]
    assert plan.turnover == pytest.approx(0.4544)
    assert plan.estimated_cost == pytest.approx(45.44)


def test_zero_orders_have_zero_estimated_cost(state) -> None:
    plan = plan_rebalance(
        state, {"AAPL": 0.12}, prices={"AAPL": 30.0},
        min_trade_notional=200_000.0, cost_bps=10.0,
    )
    payload = plan.to_dict()
    assert plan.orders == ()
    assert (payload["cost_bps"], payload["estimated_cost"]) == (10.0, 0.0)
    assert isinstance(payload["estimated_cost"], float)
    assert plan.plan_hash == _recomputed_hash(payload)


@pytest.mark.parametrize(
    ("cost_bps", "message"),
    [(-0.01, "non-negative"), (float("nan"), "finite"), (float("inf"), "finite"),
     (True, "number"), ("10", "number"), (None, "number")],
)
def test_invalid_cost_bps_is_refused(state, cost_bps, message) -> None:
    with pytest.raises(RebalanceError, match=message):
        plan_rebalance(state, {"AAPL": 0.5}, prices={"AAPL": 30.0}, cost_bps=cost_bps)


def test_cli_cost_bps_json_and_text(cli_db, tmp_path) -> None:
    as_json = _rebalance_cli(cli_db, tmp_path, "--cost-bps", "10", "--json")
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert (payload["cost_bps"], payload["estimated_cost"]) == (10.0, 96.98)
    assert payload["plan_hash"] == _recomputed_hash(payload)
    text = _rebalance_cli(cli_db, tmp_path, "--cost-bps", "10")
    assert text.exit_code == 0, text.output
    lines = text.output.splitlines()
    assert "estimated_cost=96.980000" in lines
    assert lines[-1] == f"turnover=0.969800000000 truncated=no plan_hash={payload['plan_hash']}"


def test_cli_default_output_is_unchanged(cli_db, tmp_path) -> None:
    as_json = _rebalance_cli(cli_db, tmp_path, "--json")
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.output)
    assert payload["plan_hash"] == DEFAULT_HASH
    assert "cost_bps" not in payload and "estimated_cost" not in payload
    assert set(payload) == {"orders", "skipped", "turnover", "truncated", "plan_hash"}
    text = _rebalance_cli(cli_db, tmp_path)
    assert text.exit_code == 0, text.output
    assert text.output.splitlines() == [
        "order AAPL buy 1566 notional=46980.000000 delta_weight=0.470000000000",
        "order MSFT buy 1250 notional=50000.000000 delta_weight=0.500000000000",
        f"turnover=0.969800000000 truncated=no plan_hash={DEFAULT_HASH}",
    ]


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [(("--cost-bps", "-1"), 3, "cost_bps"), (("--cost-bps", "nan"), 3, "cost_bps"),
     (("--cost-bps", "abc"), 2, "cost-bps")],
)
def test_cli_rejects_invalid_cost_bps(cli_db, tmp_path, args, code, message) -> None:
    result = _rebalance_cli(cli_db, tmp_path, *args)
    assert result.exit_code == code, result.output
    assert message in _plain(result.output)


def test_cli_rebalance_still_rejects_naive_as_of(cli_db, tmp_path) -> None:
    result = _rebalance_cli(cli_db, tmp_path, as_of="2026-03-03T00:00:00")
    assert result.exit_code == 2
    assert "timezone" in result.output
