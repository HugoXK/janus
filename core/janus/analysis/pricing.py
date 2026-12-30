"""European Black-Scholes-Merton pricing, implied volatility and greeks.

Pure and deterministic: no store, network, clock or new dependency. ``rate``
and ``dividend_yield`` are flat continuously compounded inputs. Units are
delta per 1.00 spot, gamma per 1.00 spot squared, vega per 1.00 volatility,
theta per year (``-dPrice/dT``) and rho per 1.00 rate.
"""

from __future__ import annotations

import math
from typing import Any

MAX_IMPLIED_VOL = 3.0
MIN_IMPLIED_VOL = 1e-8
RIGHTS = ("call", "put")


class PricingInputError(ValueError):
    """A pricing input is malformed; the CLI maps this to exit 2."""

    exit_code = 2


class NoArbitrageViolation(ValueError):
    """A mid lies at or outside the no-arbitrage bounds; exit 3."""

    exit_code = 3


class IVOutOfRange(ValueError):
    """The mid implies volatility outside the bracketed range; exit 3."""

    exit_code = 3


class IVNotConverged(RuntimeError):
    """The bracket did not shrink to tolerance; exit 4."""

    exit_code = 4


def _num(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PricingInputError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise PricingInputError(f"{name} must be finite, got {value!r}")
    if positive and number <= 0:
        raise PricingInputError(f"{name} must be positive, got {value!r}")
    return number


def _right(right: Any) -> str:
    if right not in RIGHTS:
        raise PricingInputError(f"right must be 'call' or 'put', got {right!r}")
    return right


def _inputs(
    spot: Any,
    strike: Any,
    time_to_expiry: Any,
    rate: Any,
    dividend_yield: Any,
    right: Any,
) -> tuple[float, float, float, float, float, str]:
    return (
        _num(spot, "spot", positive=True),
        _num(strike, "strike", positive=True),
        _num(time_to_expiry, "time_to_expiry", positive=True),
        _num(rate, "rate"),
        _num(dividend_yield, "dividend_yield"),
        _right(right),
    )


def _cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _d1_d2(
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float,
    dividend_yield: float,
    volatility: float,
) -> tuple[float, float]:
    root = volatility * math.sqrt(time_to_expiry)
    d1 = (
        math.log(spot / strike)
        + (rate - dividend_yield + 0.5 * volatility * volatility) * time_to_expiry
    ) / root
    return d1, d1 - root


def _finite(value: float, name: str) -> float:
    if not math.isfinite(value):
        raise PricingInputError(f"{name} result is not finite")
    return value


def _contract(right: str, strike: float, time_to_expiry: float) -> str:
    return f"{right} strike {strike:g} expiry T={time_to_expiry:g}"


def _price(
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float,
    dividend_yield: float,
    volatility: float,
    right: str,
) -> float:
    d1, d2 = _d1_d2(
        spot, strike, time_to_expiry, rate, dividend_yield, volatility
    )
    discounted_spot = spot * math.exp(-dividend_yield * time_to_expiry)
    discounted_strike = strike * math.exp(-rate * time_to_expiry)
    if right == "call":
        return discounted_spot * _cdf(d1) - discounted_strike * _cdf(d2)
    return discounted_strike * _cdf(-d2) - discounted_spot * _cdf(-d1)


def price(
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float,
    dividend_yield: float,
    volatility: float,
    right: str,
) -> float:
    """European price for one call or put under flat r and dividend yield."""

    s, k, t, r, q, side = _inputs(
        spot, strike, time_to_expiry, rate, dividend_yield, right
    )
    vol = _num(volatility, "volatility", positive=True)
    return _finite(_price(s, k, t, r, q, vol, side), "price")


def greeks(
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float,
    dividend_yield: float,
    volatility: float,
    right: str,
) -> dict[str, float]:
    """Closed-form delta, gamma, vega, theta and rho at the given volatility."""

    s, k, t, r, q, side = _inputs(
        spot, strike, time_to_expiry, rate, dividend_yield, right
    )
    vol = _num(volatility, "volatility", positive=True)
    d1, d2 = _d1_d2(s, k, t, r, q, vol)
    root_t = math.sqrt(t)
    phi = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    discounted_spot = s * math.exp(-q * t)
    discounted_strike = k * math.exp(-r * t)
    gamma = discounted_spot * phi / (s * s * vol * root_t)
    vega = discounted_spot * phi * root_t
    if side == "call":
        delta = discounted_spot / s * _cdf(d1)
        theta = -discounted_spot * phi * vol / (2.0 * root_t) - r * discounted_strike * _cdf(d2) + q * discounted_spot * _cdf(d1)
        rho = t * discounted_strike * _cdf(d2)
    else:
        delta = -discounted_spot / s * _cdf(-d1)
        theta = -discounted_spot * phi * vol / (2.0 * root_t) + r * discounted_strike * _cdf(-d2) - q * discounted_spot * _cdf(-d1)
        rho = -t * discounted_strike * _cdf(-d2)
    return {
        "delta": _finite(delta, "delta"),
        "gamma": _finite(gamma, "gamma"),
        "vega": _finite(vega, "vega"),
        "theta": _finite(theta, "theta"),
        "rho": _finite(rho, "rho"),
    }


def implied_volatility(
    price: float,
    spot: float,
    strike: float,
    time_to_expiry: float,
    rate: float,
    dividend_yield: float,
    right: str,
    *,
    tol: float = 1e-10,
    max_iterations: int = 200,
) -> float:
    """Invert a European mid by deterministic bisection over ``[1e-8, 3.0]``."""

    target = _num(price, "price")
    s, k, t, r, q, side = _inputs(
        spot, strike, time_to_expiry, rate, dividend_yield, right
    )
    tolerance = _num(tol, "tol", positive=True)
    if (
        isinstance(max_iterations, bool)
        or not isinstance(max_iterations, int)
        or max_iterations <= 0
    ):
        raise PricingInputError(
            f"max_iterations must be a positive integer, got {max_iterations!r}"
        )
    discounted_spot = s * math.exp(-q * t)
    discounted_strike = k * math.exp(-r * t)
    if side == "call":
        lower = max(discounted_spot - discounted_strike, 0.0)
        upper = discounted_spot
    else:
        lower = max(discounted_strike - discounted_spot, 0.0)
        upper = discounted_strike
    label = _contract(side, k, t)
    if target <= lower:
        raise NoArbitrageViolation(
            f"{label}: price {target!r} is at or below the intrinsic/no-arbitrage lower bound {lower!r}"
        )
    if target >= upper:
        raise NoArbitrageViolation(
            f"{label}: price {target!r} is at or above the discounted upper bound {upper!r}"
        )
    low = MIN_IMPLIED_VOL
    high = MAX_IMPLIED_VOL
    low_price = _price(s, k, t, r, q, low, side)
    high_price = _price(s, k, t, r, q, high, side)
    if target < low_price:
        raise IVOutOfRange(
            f"{label}: price {target!r} implies volatility below {MIN_IMPLIED_VOL}; bracketed range is [{MIN_IMPLIED_VOL}, {MAX_IMPLIED_VOL}]"
        )
    if target > high_price:
        raise IVOutOfRange(
            f"{label}: price {target!r} implies volatility above MAX_IMPLIED_VOL={MAX_IMPLIED_VOL}"
        )
    if target == low_price:
        return low
    if target == high_price:
        return high
    for _ in range(max_iterations):
        mid = (low + high) / 2.0
        if _price(s, k, t, r, q, mid, side) < target:
            low = mid
        else:
            high = mid
        if high - low <= tolerance:
            return (low + high) / 2.0
    raise IVNotConverged(
        f"{label}: bracket did not shrink to tol={tolerance} within max_iterations={max_iterations}"
    )
