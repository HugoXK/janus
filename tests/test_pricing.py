"""European BSM pricing, implied volatility and greeks: reference and fail-closed cases."""

from __future__ import annotations

import math

import pytest

from janus.analysis.pricing import (
    IVNotConverged,
    IVOutOfRange,
    MAX_IMPLIED_VOL,
    NoArbitrageViolation,
    PricingInputError,
    greeks,
    implied_volatility,
    price,
)

S = 100.0
K = 100.0
T = 1.0
R = 0.05
Q = 0.0
SIGMA = 0.20


def test_reference_prices_and_parity() -> None:
    call = price(S, K, T, R, Q, SIGMA, "call")
    put = price(S, K, T, R, Q, SIGMA, "put")

    assert call == pytest.approx(10.450583572185565, abs=1e-12)
    assert put == pytest.approx(5.573526022256971, abs=1e-12)
    assert call - put == pytest.approx(
        S * math.exp(-Q * T) - K * math.exp(-R * T), abs=1e-12
    )


def test_implied_volatility_round_trips_both_rights_and_otm_with_q() -> None:
    for right in ("call", "put"):
        target = price(S, K, T, R, Q, SIGMA, right)
        assert implied_volatility(target, S, K, T, R, Q, right) == pytest.approx(
            SIGMA, abs=1e-8
        )

    assert price(S, 110.0, 0.5, 0.04, 0.02, 0.25, "call") == pytest.approx(
        3.7044414551170597, abs=1e-12
    )
    assert price(S, 90.0, 0.5, 0.04, 0.02, 0.25, "put") == pytest.approx(
        2.5504066950274975, abs=1e-12
    )
    for strike, right in ((110.0, "call"), (90.0, "put")):
        target = price(S, strike, 0.5, 0.04, 0.02, 0.25, right)
        assert implied_volatility(
            target, S, strike, 0.5, 0.04, 0.02, right
        ) == pytest.approx(0.25, abs=1e-8)


def test_greeks_reference_parity_and_finite_differences() -> None:
    call = greeks(S, K, T, R, Q, SIGMA, "call")
    put = greeks(S, K, T, R, Q, SIGMA, "put")

    assert call == pytest.approx(
        {
            "delta": 0.6368306511756191,
            "gamma": 0.018762017345846895,
            "vega": 37.52403469169379,
            "theta": -6.414027546438197,
            "rho": 53.232481545376345,
        },
        abs=1e-12,
    )
    assert put["delta"] == pytest.approx(-0.3631693488243809, abs=1e-12)
    assert call["delta"] - put["delta"] == pytest.approx(math.exp(-Q * T), abs=1e-12)
    assert call["gamma"] == pytest.approx(put["gamma"], abs=1e-12)
    assert call["vega"] == pytest.approx(put["vega"], abs=1e-12)

    def at(**kw: float) -> float:
        return price(
            kw.get("s", S),
            K,
            kw.get("t", T),
            kw.get("r", R),
            Q,
            kw.get("v", SIGMA),
            "call",
        )

    eps = 1e-4
    assert call["delta"] == pytest.approx(
        (at(s=S + eps) - at(s=S - eps)) / (2 * eps), abs=1e-6
    )
    assert call["gamma"] == pytest.approx(
        (at(s=S + eps) - 2 * at() + at(s=S - eps)) / (eps * eps), abs=1e-6
    )
    assert call["vega"] == pytest.approx(
        (at(v=SIGMA + eps) - at(v=SIGMA - eps)) / (2 * eps), abs=1e-6
    )
    assert call["theta"] == pytest.approx(
        -(at(t=T + eps) - at(t=T - eps)) / (2 * eps), abs=1e-6
    )
    assert call["rho"] == pytest.approx(
        (at(r=R + eps) - at(r=R - eps)) / (2 * eps), abs=1e-6
    )


@pytest.mark.parametrize(
    ("overrides", "name"),
    [
        ({"spot": 0.0}, "spot"),
        ({"strike": -1.0}, "strike"),
        ({"time_to_expiry": 0.0}, "time_to_expiry"),
        ({"rate": math.nan}, "rate"),
        ({"dividend_yield": math.inf}, "dividend_yield"),
        ({"volatility": math.nan}, "volatility"),
        ({"right": "both"}, "right"),
    ],
)
def test_price_rejects_bad_inputs_by_name(overrides: dict[str, object], name: str) -> None:
    params: dict[str, object] = {
        "spot": S,
        "strike": K,
        "time_to_expiry": T,
        "rate": R,
        "dividend_yield": Q,
        "volatility": SIGMA,
        "right": "call",
    }
    params.update(overrides)
    with pytest.raises(PricingInputError, match=name):
        price(**params)  # type: ignore[arg-type]


def test_no_arbitrage_iv_range_and_non_convergence_fail_closed() -> None:
    with pytest.raises(NoArbitrageViolation, match=r"call.*lower bound"):
        implied_volatility(0.0, S, K, T, R, Q, "call")
    with pytest.raises(NoArbitrageViolation, match=r"call.*upper bound"):
        implied_volatility(S * math.exp(-Q * T), S, K, T, R, Q, "call")
    with pytest.raises(IVOutOfRange, match=f"MAX_IMPLIED_VOL={MAX_IMPLIED_VOL}"):
        implied_volatility(
            price(S, K, T, R, Q, MAX_IMPLIED_VOL, "call") + 1e-6,
            S,
            K,
            T,
            R,
            Q,
            "call",
        )
    with pytest.raises(IVNotConverged, match=r"call.*max_iterations"):
        implied_volatility(
            price(S, K, T, R, Q, SIGMA, "call"),
            S,
            K,
            T,
            R,
            Q,
            "call",
            max_iterations=1,
        )


def test_implied_volatility_validates_its_own_price_and_controls() -> None:
    with pytest.raises(PricingInputError, match="price"):
        implied_volatility(math.nan, S, K, T, R, Q, "call")
    with pytest.raises(PricingInputError, match="tol"):
        implied_volatility(1.0, S, K, T, R, Q, "call", tol=0.0)
    with pytest.raises(PricingInputError, match="max_iterations"):
        implied_volatility(1.0, S, K, T, R, Q, "call", max_iterations=0)
