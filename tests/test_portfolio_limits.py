from __future__ import annotations

from datetime import datetime

import pytest

from janus.forecast.risk import RiskThreshold
from janus.memory.store import JanusStore
from janus.portfolio.ledger import PortfolioLedger, PortfolioState, Position
from janus.portfolio.limits import (
    LimitError,
    PortfolioLimits,
    check_limits,
)

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-02T00:00:00+00:00"
T2 = "2026-03-03T00:00:00+00:00"


def _state(positions: dict[str, tuple[int, float]], *, cash: float, drawdown: float = 0.0) -> PortfolioState:
    nav = cash + sum(quantity * mark for quantity, mark in positions.values())
    built: dict[str, Position] = {}
    weights: dict[str, float] = {}
    for symbol, (quantity, mark) in positions.items():
        built[symbol] = Position(
            symbol=symbol,
            quantity=quantity,
            avg_cost=mark,
            mark=mark,
            priced=True,
        )
        weights[symbol] = round(quantity * mark / nav, 12) if nav else 0.0
    return PortfolioState(
        account_id="acct",
        currency="USD",
        as_of=datetime.fromisoformat(T1),
        cash=cash,
        positions=built,
        nav=nav,
        weights=weights,
        high_water_mark=nav,
        drawdown=drawdown,
        unpriced=(),
        state_hash="0" * 64,
    )


SECTORS = {"AAPL": "tech", "MSFT": "tech", "XOM": "energy"}


def _limits(**overrides) -> PortfolioLimits:
    params = dict(
        max_position_weight=0.4,
        max_sector_weight=0.6,
        max_gross_exposure=0.95,
        max_drawdown=0.2,
        min_cash_weight=0.05,
    )
    params.update(overrides)
    return PortfolioLimits(**params)


def test_healthy_book_is_ok() -> None:
    state = _state({"AAPL": (100, 100.0)}, cash=90_000.0)
    report = check_limits(state, _limits(), sector_of=SECTORS)
    assert report.ok is True
    assert report.warnings == ()
    assert report.failures == ()
    assert {check.metric for check in report.checks} == {
        "max_position_weight",
        "max_sector_weight",
        "max_gross_exposure",
        "max_drawdown",
        "min_cash_weight",
    }


def test_every_check_carries_a_risk_threshold() -> None:
    state = _state({"AAPL": (100, 100.0)}, cash=90_000.0)
    report = check_limits(state, _limits(), sector_of=SECTORS)
    for check in report.checks:
        assert isinstance(check.threshold, RiskThreshold)
        assert check.threshold.metric == check.metric
    directions = {check.metric: check.threshold.direction for check in report.checks}
    assert directions["min_cash_weight"] == "lower_is_worse"
    assert directions["max_position_weight"] == "higher_is_worse"


def test_a_position_at_the_warn_line_warns_without_failing() -> None:
    # position weight 0.35: limit 0.4 -> warn at 0.32
    state = _state({"AAPL": (350, 100.0)}, cash=65_000.0)
    report = check_limits(state, _limits(), sector_of=SECTORS)
    states = {check.metric: check.state for check in report.checks}
    assert states["max_position_weight"] == "warn"
    assert report.ok is True
    assert report.warnings == ("max_position_weight",)


def test_a_position_over_the_limit_fails() -> None:
    state = _state({"AAPL": (450, 100.0)}, cash=55_000.0)
    report = check_limits(state, _limits(), sector_of=SECTORS)
    states = {check.metric: check.state for check in report.checks}
    assert states["max_position_weight"] == "fail"
    assert report.ok is False
    assert "max_position_weight" in report.failures


def test_sector_weight_sums_the_sector() -> None:
    # AAPL 0.18 + MSFT 0.18 = 0.36 tech; limit 0.3 -> fail
    state = _state({"AAPL": (180, 100.0), "MSFT": (180, 100.0)}, cash=64_000.0)
    report = check_limits(
        state, _limits(max_sector_weight=0.3), sector_of=SECTORS
    )
    states = {check.metric: check.state for check in report.checks}
    assert states["max_sector_weight"] == "fail"
    check = next(c for c in report.checks if c.metric == "max_sector_weight")
    assert check.value == pytest.approx(0.36)


def test_gross_exposure_sums_all_positions() -> None:
    state = _state({"AAPL": (300, 100.0), "XOM": (300, 100.0)}, cash=40_000.0)
    report = check_limits(state, _limits(max_gross_exposure=0.5), sector_of=SECTORS)
    check = next(c for c in report.checks if c.metric == "max_gross_exposure")
    assert check.value == pytest.approx(0.6)
    assert check.state == "fail"


def test_drawdown_reads_the_state() -> None:
    state = _state({"AAPL": (100, 100.0)}, cash=90_000.0, drawdown=0.25)
    report = check_limits(state, _limits(max_drawdown=0.2), sector_of=SECTORS)
    check = next(c for c in report.checks if c.metric == "max_drawdown")
    assert check.state == "fail"


def test_min_cash_weight_is_lower_is_worse() -> None:
    state = _state({"AAPL": (950, 100.0)}, cash=5_000.0)
    report = check_limits(state, _limits(min_cash_weight=0.1), sector_of=SECTORS)
    check = next(c for c in report.checks if c.metric == "min_cash_weight")
    assert check.value == pytest.approx(0.05)
    assert check.state == "fail"


def test_missing_sector_names_the_symbol() -> None:
    state = _state({"AAPL": (100, 100.0), "TSLA": (10, 100.0)}, cash=80_000.0)
    with pytest.raises(LimitError, match="TSLA"):
        check_limits(state, _limits(), sector_of=SECTORS)


def test_to_dict_is_sorted_by_metric() -> None:
    state = _state({"AAPL": (100, 100.0)}, cash=90_000.0)
    payload = check_limits(state, _limits(), sector_of=SECTORS).to_dict()
    metrics = [check["metric"] for check in payload["checks"]]
    assert metrics == sorted(metrics)
    assert payload["ok"] is True
    assert payload["failures"] == []


def test_limits_validation_names_the_field() -> None:
    with pytest.raises(LimitError, match="max_drawdown"):
        _limits(max_drawdown=0.0)
    with pytest.raises(LimitError, match="min_cash_weight"):
        _limits(min_cash_weight=0.0)


def test_ledger_state_feeds_the_check(tmp_path) -> None:
    store = JanusStore(tmp_path / "limits.sqlite")
    ledger = PortfolioLedger(store)
    ledger.open_account("acct", as_of=T0, opening_cash=100_000.0)
    ledger.record_fill(
        "acct", as_of=T1, symbol="AAPL", side="buy", quantity=100, price=100.0, source="t"
    )
    state = ledger.state("acct", as_of=T2)
    report = check_limits(state, _limits(), sector_of=SECTORS)
    assert report.ok is True
    store.close()
