"""Book-level risk budget (#134 slice 1)."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone

import pandas as pd
import pytest

from janus.portfolio.risk_budget import (
    BudgetInputError,
    InsufficientHistory,
    risk_budget,
)

AS_OF = datetime(2026, 3, 2, tzinfo=timezone.utc)


def _panel(patterns: dict[str, list[float]], *, sessions: int = 80) -> pd.DataFrame:
    """A close panel whose daily returns follow each symbol's pattern exactly."""

    dates = pd.bdate_range(end="2026-02-27", periods=sessions + 1, tz="UTC")
    columns = {}
    for symbol, pattern in patterns.items():
        returns = [pattern[index % len(pattern)] for index in range(sessions)]
        closes = [100.0]
        for change in returns:
            closes.append(closes[-1] * (1.0 + change))
        columns[symbol] = closes
    return pd.DataFrame(columns, index=dates)


# Two independent series: A moves on even days, B on odd days, so the sample
# covariance is diagonal and every term below is arithmetic, not a fit.
A_PATTERN = [0.01, 0.0, -0.01, 0.0]
B_PATTERN = [0.0, 0.02, 0.0, -0.02]


def _book(tmp_path=None, **overrides):
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    kwargs = dict(
        forecasts={"AAA": 0.70, "BBB": 0.60},
        prices=prices,
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=1.0,
        max_weight=1.0,
        budget_weight=1.0,
        min_notional=0.0,
    )
    kwargs.update(overrides)
    return risk_budget(**kwargs)


def test_covariance_and_risk_contributions_match_the_hand_fixture() -> None:
    report = _book()

    weights = pd.Series({name.symbol: name.weight for name in report.names})
    returns = pd.DataFrame(
        {
            symbol: _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})[symbol]
            .pct_change()
            .dropna()
            for symbol in weights.index
        }
    )
    covariance = returns.cov()
    block = covariance.loc[weights.index, weights.index]
    expected_sigma = math.sqrt(float(weights @ block @ weights))
    expected = (block @ weights) * weights / (weights @ block @ weights).sum()

    assert report.sigma_p == pytest.approx(expected_sigma, abs=1e-12)
    for name in report.names:
        assert name.risk_contribution == pytest.approx(
            float(expected[name.symbol]), abs=1e-12
        )
    assert sum(name.risk_contribution for name in report.names) == pytest.approx(
        1.0, abs=1e-12
    )


def test_the_same_call_twice_is_byte_identical_and_hash_is_recomputable() -> None:
    first = _book()
    second = _book()

    assert first.to_dict() == second.to_dict()
    payload = first.to_dict()
    digest = payload.pop("budget_hash")
    recomputed = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert digest == recomputed


def test_bars_after_as_of_cannot_move_the_budget() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    spiked = prices.copy()
    future = pd.DataFrame(
        {"AAA": [10_000.0], "BBB": [10_000.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-03-03", tz="UTC")]),
    )
    spiked = pd.concat([spiked, future])

    baseline = _book(prices=prices).to_dict()
    after = _book(prices=spiked).to_dict()

    assert after["names"] == baseline["names"]
    assert after["sigma_p"] == baseline["sigma_p"]


def test_naive_as_of_is_refused() -> None:
    with pytest.raises(BudgetInputError, match="timezone-aware"):
        _book(as_of=datetime(2026, 3, 2))


def test_a_panel_that_starts_after_as_of_names_the_first_bar() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    with pytest.raises(BudgetInputError) as error:
        _book(prices=prices, as_of=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert "2020-01-01" in str(error.value)


def test_a_thin_history_is_insufficient_and_names_the_symbol() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    with pytest.raises(InsufficientHistory) as error:
        _book(prices=prices.iloc[-30:])
    message = str(error.value)
    assert "AAA" in message or "BBB" in message
    assert "60" in message


def test_a_flat_series_is_refused_instead_of_zero_volatility() -> None:
    prices = _panel({"AAA": [0.0], "BBB": B_PATTERN})
    with pytest.raises(InsufficientHistory) as error:
        _book(prices=prices)
    assert "AAA" in str(error.value)


def test_drawdown_over_budget_scales_every_weight() -> None:
    scaled = _book(drawdown_budget=0.01)
    assert scaled.status == "drawdown_scaled"
    assert scaled.scale < 1.0
    assert scaled.scale == pytest.approx(0.01 / scaled.drawdown_proxy, rel=1e-12)
    unscaled = _book(drawdown_budget=1.0)
    assert unscaled.scale == 1.0
    for scaled_name, plain_name in zip(scaled.names, unscaled.names):
        assert scaled_name.weight == pytest.approx(
            plain_name.weight * scaled.scale, rel=1e-12
        )
        assert scaled_name.weight <= plain_name.weight


def test_weights_never_exceed_one_and_the_rest_is_cash() -> None:
    report = _book()
    total = sum(name.weight for name in report.names)
    assert total <= 1.0
    assert report.cash_weight == pytest.approx(1.0 - total, abs=1e-12)


def test_capacity_caps_the_weight_at_the_participation_notional() -> None:
    prices = _panel({"AAA": A_PATTERN, "BBB": B_PATTERN})
    volumes = pd.DataFrame(
        {"AAA": 10.0, "BBB": 1e9}, index=prices.index
    )  # AAA ADV is tiny: ~1000 USD
    report = _book(prices=prices, volumes=volumes, participation_rate=0.10)

    aaa = next(name for name in report.names if name.symbol == "AAA")
    assert aaa.status == "capacity_capped"
    assert aaa.capacity_weight == pytest.approx(0.10 * aaa.adv_usd / 1_000_000.0)
    assert aaa.weight <= aaa.capacity_weight + 1e-12


def test_zero_edge_is_a_normal_result_not_an_error() -> None:
    report = _book(forecasts={"AAA": 0.50, "BBB": 0.40})
    assert report.status == "zero_edge"
    assert all(name.status == "zero_edge" for name in report.names)
    assert all(name.weight == 0.0 and name.shares == 0 for name in report.names)
    assert report.cash_weight == 1.0


def test_concentration_warns_without_cutting() -> None:
    report = _book(forecasts={"AAA": 0.99, "BBB": 0.51}, max_weight=1.0)
    assert report.status == "concentration"
    assert report.max_contribution > 0.5
    assert any(name.weight > 0 for name in report.names)


def test_bad_parameters_are_named() -> None:
    for overrides, needle in (
        ({"drawdown_budget": 0.0}, "drawdown_budget"),
        ({"equity": 0.0}, "equity"),
        ({"confidence": 1.0}, "confidence"),
        ({"horizon_days": 0}, "horizon_days"),
        ({"max_weight": 0.0}, "max_weight"),
        ({"forecasts": {}}, "forecasts"),
    ):
        with pytest.raises(BudgetInputError, match=needle):
            _book(**overrides)


def test_a_symbol_missing_from_the_panel_is_named() -> None:
    with pytest.raises(BudgetInputError, match="CCC"):
        _book(forecasts={"AAA": 0.7, "CCC": 0.7})



def test_a_book_that_sums_past_one_is_scaled_to_full_investment() -> None:
    # Fifteen names at the default 10% cap with p=0.90 want 150% of equity.
    names = {f"S{index:02d}": [0.0001, -0.0001, 0.0001, -0.0001] for index in range(15)}
    prices = _panel(names)
    report = risk_budget(
        {symbol: 0.90 for symbol in names},
        prices,
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=1.0,
    )

    assert report.status == "gross_scaled"
    assert sum(name.weight for name in report.names) <= 1.0
    assert report.cash_weight >= 0.0
    assert report.scale < 1.0
    assert sum(name.notional for name in report.names) <= 1_000_000.0


def test_sigma_p_describes_the_book_the_report_returns() -> None:
    """A gross clamp must be inside the volatility, not beside it.

    `sigma_p` is not scale-invariant, so measuring it before the clamp
    publishes the risk of a portfolio the report does not hand back — exactly
    the gross factor that was removed from the weights. Recomputed here from
    the returned weights and the same panel covariance, the two must agree, and
    the published figure must be the smaller one.
    """

    names = {f"S{index:02d}": [0.0001, -0.0001, 0.0001, -0.0001] for index in range(15)}
    prices = _panel(names)
    report = risk_budget(
        {symbol: 0.90 for symbol in names},
        prices,
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=1.0,
    )

    assert report.status == "gross_scaled"
    assert report.scale < 1.0
    returns = prices.pct_change(fill_method=None).dropna()
    held = [name.weight for name in report.names]
    covariance = returns.cov().loc[list(names), list(names)]
    recomputed = math.sqrt(float(pd.Series(held, index=list(names)) @ covariance @ pd.Series(held, index=list(names))))
    assert report.sigma_p == pytest.approx(recomputed, rel=1e-12, abs=1e-12)
    # The budget this report claims to respect is the budget of the held book.
    drawdown = report.z_score * report.sigma_p * math.sqrt(report.horizon_days)
    assert report.drawdown_proxy == pytest.approx(drawdown, rel=1e-12, abs=1e-12)
    assert report.drawdown_proxy <= report.drawdown_budget + 1e-12


def test_a_name_below_min_notional_stays_refused() -> None:
    report = _book(
        forecasts={"AAA": 0.51, "BBB": 0.51},
        min_notional=50_000.0,
    )

    for name in report.names:
        assert name.weight == 0.0
        assert name.notional == 0.0
        assert name.shares == 0
        assert name.status == "below_min_notional"
    assert report.cash_weight == 1.0


def test_a_name_dropped_after_scaling_carries_no_risk() -> None:
    """The shares are over the book the report hands back.

    Scaling can push a name below `min_notional` after the weights were
    chosen. Contributions are scale-invariant only while every name stays in
    the book; when one leaves, its share has to be renormalised over the names
    that remain, or the report says "all cash" and "this name is 100% of the
    risk" at the same time.
    """

    report = risk_budget(
        {"AAA": 0.90, "BBB": 0.55},
        _panel({"AAA": A_PATTERN, "BBB": B_PATTERN}),
        as_of=AS_OF,
        equity=1_000_000.0,
        drawdown_budget=0.0034,
        max_weight=0.5,
        min_notional=30_000.0,
    )

    held = [name for name in report.names if name.weight > 0.0]
    dropped = [name for name in report.names if name.weight == 0.0]
    assert held and dropped, "the fixture must keep one name and drop one"
    assert sum(name.risk_contribution for name in held) == pytest.approx(
        1.0, abs=1e-12
    )
    for name in dropped:
        assert name.risk_contribution == pytest.approx(0.0, abs=1e-12)
    assert sum(name.risk_contribution for name in report.names) == pytest.approx(
        1.0, abs=1e-12
    )


def test_a_fractional_horizon_is_refused() -> None:
    with pytest.raises(BudgetInputError, match="whole number of sessions"):
        _book(horizon_days=1.5)
