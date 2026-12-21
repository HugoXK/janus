"""Deterministic rebalancing plan (#65).

``plan_rebalance`` turns a replayed state plus target weights into an ordered
list of trades. It never executes anything: the caller gets a plan it can
review, and the same inputs always produce the same ``plan_hash``. Sells only
reduce an existing holding to zero, so a target of 0 can never create a short.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any

WEIGHT_DECIMALS = 12


class RebalanceError(ValueError):
    """The targets, prices, or limits cannot produce a plan."""


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RebalanceError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise RebalanceError(f"{field} must be finite, got {value!r}")
    return number


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _digest(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _shares(delta_weight: float, nav: float, price: float) -> int:
    """``floor(|delta_weight| * nav / price)`` in exact decimal arithmetic."""

    numerator = Decimal(str(abs(delta_weight))) * Decimal(str(nav))
    return int((numerator / Decimal(str(price))).to_integral_value(
        rounding=ROUND_FLOOR
    ))


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str
    quantity: int
    notional: float
    delta_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "notional": self.notional,
            "delta_weight": self.delta_weight,
        }


@dataclass(frozen=True)
class Skipped:
    symbol: str
    reason: str
    notional: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "reason": self.reason,
            "notional": self.notional,
        }


@dataclass(frozen=True)
class RebalancePlan:
    orders: tuple[Order, ...]
    skipped: tuple[Skipped, ...]
    turnover: float
    truncated: bool
    plan_hash: str
    cost_bps: float = 0.0
    estimated_cost: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "orders": [order.to_dict() for order in self.orders],
            "skipped": [item.to_dict() for item in self.skipped],
            "turnover": self.turnover,
            "truncated": self.truncated,
            "plan_hash": self.plan_hash,
        }
        if self.cost_bps > 0.0:
            payload["cost_bps"] = self.cost_bps
            payload["estimated_cost"] = self.estimated_cost
        return payload


def plan_rebalance(
    state: Any,
    targets: dict[str, float],
    *,
    prices: dict[str, float],
    min_trade_notional: float = 0.0,
    max_turnover: float | None = None,
    cost_bps: float = 0.0,
) -> RebalancePlan:
    """Plan trades from ``state`` to ``targets``, ordered by symbol.

    Target weights are normalised to sum to one. A trade whose absolute
    notional is below ``min_trade_notional`` is skipped. With ``max_turnover``
    (a fraction of NAV), the plan drops whole trades in ascending order of
    ``|delta_weight|`` — the smallest deviation first — until the remaining
    turnover fits; dropped trades appear in ``skipped`` with
    ``reason: max_turnover``.

    With positive ``cost_bps`` the plan adds ``cost_bps`` and
    ``estimated_cost`` (linear cost over the final orders); both enter
    ``plan_hash``. The default ``0.0`` leaves output and hash unchanged.
    """

    nav = _number(getattr(state, "nav", 0.0), "state.nav")
    if nav <= 0.0:
        raise RebalanceError(f"state.nav must be positive, got {nav!r}")
    if not isinstance(targets, dict) or not targets:
        raise RebalanceError("targets must be a non-empty object")
    cleaned_targets: dict[str, float] = {}
    for raw_symbol, raw_weight in targets.items():
        symbol = str(raw_symbol)
        if not symbol.strip():
            raise RebalanceError("target symbols must be non-empty")
        weight = _number(raw_weight, f"targets[{symbol}]")
        if weight < 0.0:
            raise RebalanceError(
                f"targets[{symbol}] must be non-negative, got {weight!r}"
            )
        cleaned_targets[symbol] = weight
    total = sum(cleaned_targets.values())
    if total <= 0.0:
        raise RebalanceError("targets must carry positive weight")
    normalised = {
        symbol: weight / total for symbol, weight in cleaned_targets.items()
    }
    if not isinstance(prices, dict):
        raise RebalanceError("prices must be an object")
    min_trade_notional = _number(min_trade_notional, "min_trade_notional")
    if min_trade_notional < 0.0:
        raise RebalanceError(
            f"min_trade_notional must be non-negative, got {min_trade_notional!r}"
        )
    cost_bps = _number(cost_bps, "cost_bps")
    if cost_bps < 0.0:
        raise RebalanceError(
            f"cost_bps must be non-negative, got {cost_bps!r}"
        )
    turnover_cap: float | None = None
    if max_turnover is not None:
        turnover_cap = _number(max_turnover, "max_turnover")
        if turnover_cap <= 0.0:
            raise RebalanceError(
                f"max_turnover must be positive, got {turnover_cap!r}"
            )

    holdings = {
        symbol: position.quantity
        for symbol, position in getattr(state, "positions", {}).items()
        if position.quantity > 0
    }
    current_weights = {
        symbol: float(getattr(state, "weights", {}).get(symbol, 0.0))
        for symbol in set(holdings) | set(normalised)
    }

    def price_of(symbol: str) -> float:
        if symbol not in prices:
            raise RebalanceError(f"prices is missing a price for {symbol}")
        price = _number(prices[symbol], f"prices[{symbol}]")
        if price <= 0.0:
            raise RebalanceError(f"prices[{symbol}] must be positive, got {price!r}")
        return price

    orders: list[Order] = []
    skipped: list[Skipped] = []
    for symbol in sorted(set(normalised) | set(holdings)):
        price = price_of(symbol)
        target_weight = normalised.get(symbol, 0.0)
        current_weight = current_weights[symbol]
        delta_weight = target_weight - current_weight
        notional = delta_weight * nav
        held = holdings.get(symbol, 0)
        if delta_weight < 0.0:
            # Long-only: a sell can only shrink a holding, never open a short.
            if held == 0:
                skipped.append(Skipped(symbol, "no_holding_to_sell", 0.0))
                continue
            quantity = min(_shares(delta_weight, nav, price), held)
            notional = -quantity * price
        else:
            quantity = _shares(delta_weight, nav, price)
            notional = quantity * price
        if abs(notional) < min_trade_notional:
            skipped.append(Skipped(symbol, "below_min_notional", round(notional, 6)))
            continue
        if quantity == 0:
            skipped.append(Skipped(symbol, "below_one_share", round(notional, 6)))
            continue
        orders.append(
            Order(
                symbol=symbol,
                side="buy" if delta_weight > 0.0 else "sell",
                quantity=quantity,
                notional=round(abs(notional), 6),
                delta_weight=round(delta_weight, WEIGHT_DECIMALS),
            )
        )

    truncated = False
    if turnover_cap is not None:
        turnover = sum(order.notional for order in orders) / nav
        if turnover > turnover_cap:
            truncated = True
            dropped: set[str] = set()
            remaining = turnover
            for order in sorted(
                orders, key=lambda item: (abs(item.delta_weight), item.symbol)
            ):
                if remaining <= turnover_cap:
                    break
                dropped.add(order.symbol)
                remaining -= order.notional / nav
                skipped.append(
                    Skipped(order.symbol, "max_turnover", order.notional)
                )
            orders = [order for order in orders if order.symbol not in dropped]

    orders.sort(key=lambda item: item.symbol)
    skipped.sort(key=lambda item: (item.symbol, item.reason))
    turnover = round(sum(order.notional for order in orders) / nav, WEIGHT_DECIMALS)
    estimated_cost = (
        round(sum((order.notional * cost_bps / 10000.0 for order in orders), 0.0), 6)
        if cost_bps > 0.0
        else 0.0
    )
    payload = {
        "orders": [order.to_dict() for order in orders],
        "skipped": [item.to_dict() for item in skipped],
        "turnover": turnover,
        "truncated": truncated,
    }
    if cost_bps > 0.0:
        payload["cost_bps"] = cost_bps
        payload["estimated_cost"] = estimated_cost
    return RebalancePlan(
        orders=tuple(orders),
        skipped=tuple(skipped),
        turnover=turnover,
        truncated=truncated,
        plan_hash=_digest(payload),
        cost_bps=cost_bps,
        estimated_cost=estimated_cost,
    )
