"""Position sizing from a recorded probability and an explicit risk budget (#65).

The sizing decision is the one place where a forecast turns into money, so it is
a pure function: no store, no clock, no network, no RNG. Shares are computed
with ``Decimal`` over the textual form of the inputs so float dust can never
flip a floor by one share.

AC1 names the parameters ``probability``, ``price``, ``payoff_ratio``,
``budget_weight``, ``max_weight``, ``fractional_kelly``, ``adv_usd``,
``participation_rate`` and ``min_notional``, but its own formula
(``shares = floor(target_weight * equity / price)``) and the ``portfolio size``
CLI (``--equity``) both need the account equity, which the signature omitted.
``equity`` is therefore a required keyword here; that is the only parameter
added to the card's list.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Optional

WEIGHT_DECIMALS = 12


class SizingError(ValueError):
    """A sizing input is missing, out of range, or not a finite number."""


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SizingError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise SizingError(f"{field} must be finite, got {value!r}")
    return number


def _shares_for(weight: float, equity: float, price: float) -> int:
    """``floor(weight * equity / price)`` without binary-float dust."""

    numerator = Decimal(str(weight)) * Decimal(str(equity))
    return int((numerator / Decimal(str(price))).to_integral_value(
        rounding=ROUND_FLOOR
    ))


def _shares_for_notional(notional: float, price: float) -> int:
    """``floor(notional / price)`` without binary-float dust."""

    return int((Decimal(str(notional)) / Decimal(str(price))).to_integral_value(
        rounding=ROUND_FLOOR
    ))


@dataclass(frozen=True)
class PositionSize:
    """One sizing decision, with every assumption echoed for re-computation."""

    probability: float
    price: float
    payoff_ratio: float
    equity: float
    budget_weight: float
    max_weight: float
    fractional_kelly: float
    kelly: float
    target_weight: float
    shares: int
    notional: float
    capacity_capped: bool
    below_min_notional: bool
    adv_usd: Optional[float] = None
    participation_rate: Optional[float] = None
    min_notional: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "probability": self.probability,
            "price": self.price,
            "payoff_ratio": self.payoff_ratio,
            "equity": self.equity,
            "budget_weight": self.budget_weight,
            "max_weight": self.max_weight,
            "fractional_kelly": self.fractional_kelly,
            "kelly": self.kelly,
            "target_weight": self.target_weight,
            "shares": self.shares,
            "notional": self.notional,
            "capacity_capped": self.capacity_capped,
            "below_min_notional": self.below_min_notional,
            "adv_usd": self.adv_usd,
            "participation_rate": self.participation_rate,
            "min_notional": self.min_notional,
        }


def size_position(
    *,
    probability: float,
    price: float,
    payoff_ratio: float,
    budget_weight: float,
    max_weight: float,
    equity: float,
    fractional_kelly: float = 0.5,
    adv_usd: Optional[float] = None,
    participation_rate: Optional[float] = None,
    min_notional: float = 0.0,
) -> PositionSize:
    """Size one long position: Kelly, then the budget/max clamps, then the book.

    ``kelly = (probability * payoff_ratio - (1 - probability)) / payoff_ratio``
    and ``target_weight = min(max_weight, budget_weight, max(0, fractional_kelly
    * kelly))``, so a negative Kelly is flat rather than short. ``adv_usd`` and
    ``participation_rate`` cap the notional at ``participation_rate * adv_usd``
    (the caller passes ``capacity_bands[].max_notional_usd`` verbatim; impact is
    not recomputed here).
    """

    probability = _finite(probability, "probability")
    if not 0.0 < probability < 1.0:
        raise SizingError(f"probability must be in (0, 1), got {probability!r}")
    price = _finite(price, "price")
    if price <= 0.0:
        raise SizingError(f"price must be positive, got {price!r}")
    payoff_ratio = _finite(payoff_ratio, "payoff_ratio")
    if payoff_ratio <= 0.0:
        raise SizingError(f"payoff_ratio must be positive, got {payoff_ratio!r}")
    budget_weight = _finite(budget_weight, "budget_weight")
    if not 0.0 <= budget_weight <= 1.0:
        raise SizingError(f"budget_weight must be in [0, 1], got {budget_weight!r}")
    max_weight = _finite(max_weight, "max_weight")
    if not 0.0 < max_weight <= 1.0:
        raise SizingError(f"max_weight must be in (0, 1], got {max_weight!r}")
    equity = _finite(equity, "equity")
    if equity <= 0.0:
        raise SizingError(f"equity must be positive, got {equity!r}")
    fractional_kelly = _finite(fractional_kelly, "fractional_kelly")
    if not 0.0 <= fractional_kelly <= 1.0:
        raise SizingError(
            f"fractional_kelly must be in [0, 1], got {fractional_kelly!r}"
        )
    min_notional = _finite(min_notional, "min_notional")
    if min_notional < 0.0:
        raise SizingError(f"min_notional must be non-negative, got {min_notional!r}")
    if (adv_usd is None) != (participation_rate is None):
        raise SizingError("adv_usd and participation_rate must be given together")
    if adv_usd is not None:
        adv_usd = _finite(adv_usd, "adv_usd")
        if adv_usd <= 0.0:
            raise SizingError(f"adv_usd must be positive, got {adv_usd!r}")
        participation_rate = _finite(participation_rate, "participation_rate")
        if not 0.0 < participation_rate <= 1.0:
            raise SizingError(
                "participation_rate must be in (0, 1], "
                f"got {participation_rate!r}"
            )

    kelly = (probability * payoff_ratio - (1.0 - probability)) / payoff_ratio
    target_weight = min(
        max_weight,
        budget_weight,
        max(0.0, fractional_kelly * kelly),
    )
    kelly = round(kelly, WEIGHT_DECIMALS)
    target_weight = round(max(0.0, target_weight), WEIGHT_DECIMALS)

    shares = _shares_for(target_weight, equity, price)
    capacity_capped = False
    if adv_usd is not None and participation_rate is not None:
        cap = participation_rate * adv_usd
        if shares * price > cap:
            shares = _shares_for_notional(cap, price)
            capacity_capped = True

    notional = round(shares * price, WEIGHT_DECIMALS)
    below_min_notional = notional < min_notional
    if below_min_notional:
        shares = 0
        notional = 0.0

    return PositionSize(
        probability=probability,
        price=price,
        payoff_ratio=payoff_ratio,
        equity=equity,
        budget_weight=budget_weight,
        max_weight=max_weight,
        fractional_kelly=fractional_kelly,
        kelly=kelly,
        target_weight=target_weight,
        shares=shares,
        notional=notional,
        capacity_capped=capacity_capped,
        below_min_notional=below_min_notional,
        adv_usd=adv_usd,
        participation_rate=participation_rate,
        min_notional=min_notional,
    )
