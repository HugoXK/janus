from __future__ import annotations

import json

import pytest

from janus.memory.store import JanusStore
from janus.portfolio.ledger import PortfolioLedger
from janus.portfolio.rebalance import (
    RebalanceError,
    plan_rebalance,
)

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"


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
