"""Execution and capacity simulation over recorded liquidity profiles.

This is a *simulator*, not an execution path. Given a batch of orders and the
as-of liquidity profiles that ``janus.analysis.liquidity`` already produces, it
answers one question: if these orders were worked at the configured
participation cap, how much would fill, how much would be left unfilled, and
what would the modelled cost be? No broker, no venue, no order book, no
network, and no claim about returns.

The module is pure and deterministic: every input is explicit, every read is
stamped by the caller's ``as_of``, and there is no wall clock, randomness or
I/O. Identical arguments produce byte-identical ``to_dict()`` output.

Failures are typed, never a silent zero. A missing profile, a profile stamped
at a different ``as_of``, a naive timestamp, a non-positive ADV or an empty
capacity-band set raise instead of producing a row whose cost happens to be
zero.

The cost model is the card's single ``linear`` model:

* ``participation = notional_usd / adv_usd``; above ``participation_rate`` the
  fill is truncated to ``participation_rate * adv_usd`` and the remainder is
  reported as unfilled;
* ``half_spread_bps = 0.5 * spread_roll * 10_000``;
* ``impact_bps`` is the ``impact_bps`` of the smallest capacity band whose
  participation rate is at least the order's participation (the largest band's
  value and ``band_capped=True`` when no band is large enough);
* ``total_cost_usd = filled_notional_usd * (half_spread_bps + impact_bps) /
  10_000 + borrow_cost_usd`` with
  ``borrow_cost_usd = filled_notional_usd * borrow_bps_annual / 10_000 *
  holding_days / 365``.

Borrow and delisting have no data source in the repository, so they are
explicit input assumptions recorded in ``ExecutionReport.assumptions`` rather
than silent zeros.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Literal, Mapping

from ..analysis.liquidity import CapacityBand

#: The only cost model implemented by this card. The field exists so a future
#: non-linear model can be added without changing the report shape.
LINEAR_COST_MODEL = "linear"

#: Basis points per unit of a fraction (``0.002`` -> ``20`` bps).
_BPS = 10_000.0

#: Day count used by the borrow-cost assumption.
_DAYS_PER_YEAR = 365.0

_SIDES = ("buy", "sell")


class ExecutionError(ValueError):
    """Base class for execution-simulation input failures."""


class ExecutionInputError(ExecutionError):
    """A profile or an order is not usable for a simulation."""


class MissingLiquidityProfile(ExecutionError):
    """No liquidity profile was supplied for an order's entity."""


class StaleLiquidityInput(ExecutionError):
    """A liquidity profile is stamped at a different ``as_of`` than the run."""


def _number(value: Any, *, label: str) -> float:
    """Return ``value`` as a finite float, or raise naming the field."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionInputError(f"{label} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ExecutionInputError(f"{label} must be finite, got {value!r}")
    return number


def _aware(value: Any, *, label: str) -> datetime:
    """Return ``value`` normalised to UTC, rejecting a naive timestamp.

    This mirrors the rejection in ``analysis/liquidity.py``: a naive timestamp
    is ambiguous, so it is refused instead of being coerced to UTC. The card
    asks for ``TypeError`` here, where the liquidity module raises its own
    ``LiquidityInputError``.
    """

    if not isinstance(value, datetime):
        raise TypeError(f"{label} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise TypeError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class ExecutionConfig:
    """Participation cap, borrow assumption and the one implemented cost model.

    ``holding_days`` is required and has no default: a default would silently
    change the borrow cost of every caller that forgot it.
    """

    participation_rate: float = 0.10
    borrow_bps_annual: float | None = None
    cost_model: str = LINEAR_COST_MODEL
    holding_days: int = field(kw_only=True)

    def __post_init__(self) -> None:
        rate = _number(self.participation_rate, label="participation_rate")
        if not 0.0 < rate <= 1.0:
            raise ValueError("participation_rate must be in (0, 1]")
        if isinstance(self.holding_days, bool) or not isinstance(self.holding_days, int):
            raise ValueError("holding_days must be an integer")
        if self.holding_days < 0:
            raise ValueError("holding_days cannot be negative")
        if self.borrow_bps_annual is not None:
            borrow = _number(self.borrow_bps_annual, label="borrow_bps_annual")
            if borrow < 0.0:
                raise ValueError("borrow_bps_annual cannot be negative")
        if self.cost_model != LINEAR_COST_MODEL:
            raise ValueError(
                f"cost_model must be {LINEAR_COST_MODEL!r}, got {self.cost_model!r}"
            )


@dataclass(frozen=True)
class ExecutionOrder:
    """One order to be simulated, in USD notional."""

    entity_id: str
    side: Literal["buy", "sell"]
    notional_usd: float
    delist_flag: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.entity_id, str) or not self.entity_id.strip():
            raise ExecutionInputError("order entity_id must be a non-empty string")
        if self.side not in _SIDES:
            raise ExecutionInputError(
                f"order side must be 'buy' or 'sell', got {self.side!r}"
            )
        notional = _number(
            self.notional_usd, label=f"order notional_usd for {self.entity_id}"
        )
        if notional <= 0.0:
            raise ExecutionInputError(
                f"order notional_usd for {self.entity_id} must be positive, "
                f"got {notional!r}"
            )
        if not isinstance(self.delist_flag, bool):
            raise ExecutionInputError("order delist_flag must be a boolean")


@dataclass(frozen=True)
class EntityLiquidity:
    """The subset of ``LiquidityReport`` the simulator consumes.

    Callers pass this in; the simulator never reads a store. ``capacity_bands``
    are the bands ``janus liquidity`` already reports for the same ``as_of``.
    """

    as_of: datetime
    adv_usd: float
    spread_roll: float
    capacity_bands: tuple[CapacityBand, ...]


@dataclass(frozen=True)
class ExecutionFill:
    """One simulated fill and its modelled cost."""

    entity_id: str
    side: str
    requested_notional_usd: float
    filled_notional_usd: float
    unfilled_notional_usd: float
    participation: float
    half_spread_bps: float
    impact_bps: float
    borrow_cost_usd: float
    total_cost_usd: float
    truncated: bool
    band_capped: bool
    delisting_flagged: bool

    def to_dict(self) -> dict[str, Any]:
        return dict(
            sorted(
                {
                    "entity_id": self.entity_id,
                    "side": self.side,
                    "requested_notional_usd": self.requested_notional_usd,
                    "filled_notional_usd": self.filled_notional_usd,
                    "unfilled_notional_usd": self.unfilled_notional_usd,
                    "participation": self.participation,
                    "half_spread_bps": self.half_spread_bps,
                    "impact_bps": self.impact_bps,
                    "borrow_cost_usd": self.borrow_cost_usd,
                    "total_cost_usd": self.total_cost_usd,
                    "truncated": self.truncated,
                    "band_capped": self.band_capped,
                    "delisting_flagged": self.delisting_flagged,
                }.items()
            )
        )


@dataclass(frozen=True)
class ExecutionSummary:
    """A no-cost or costed aggregate over the report's rows."""

    filled_notional_usd: float
    unfilled_notional_usd: float
    total_cost_usd: float

    def to_dict(self) -> dict[str, float]:
        return dict(
            sorted(
                {
                    "filled_notional_usd": self.filled_notional_usd,
                    "unfilled_notional_usd": self.unfilled_notional_usd,
                    "total_cost_usd": self.total_cost_usd,
                }.items()
            )
        )


@dataclass(frozen=True)
class ExecutionReport:
    """A deterministic execution-and-capacity report for one batch of orders."""

    as_of: datetime
    rows: tuple[ExecutionFill, ...]
    no_cost: ExecutionSummary
    costed: ExecutionSummary
    net_filled_notional_usd: float
    assumptions: tuple[str, ...]
    participation_rate: float
    borrow_bps_annual: float | None
    cost_model: str
    holding_days: int

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "as_of": self.as_of.isoformat(),
            "rows": [row.to_dict() for row in self.rows],
            "no_cost": self.no_cost.to_dict(),
            "costed": self.costed.to_dict(),
            "net_filled_notional_usd": self.net_filled_notional_usd,
            "assumptions": list(self.assumptions),
            "config": {
                "participation_rate": self.participation_rate,
                "borrow_bps_annual": self.borrow_bps_annual,
                "cost_model": self.cost_model,
                "holding_days": self.holding_days,
            },
        }
        return dict(sorted(payload.items()))


def _validate_profile(entity_id: str, profile: Any, stamp: datetime) -> EntityLiquidity:
    """Check one profile against the run's ``as_of`` and return it."""

    if not isinstance(profile, EntityLiquidity):
        raise ExecutionInputError(
            f"{entity_id}: liquidity profile must be an EntityLiquidity"
        )

    profile_stamp = _aware(profile.as_of, label=f"{entity_id} profile as_of")
    if profile_stamp != stamp:
        raise StaleLiquidityInput(
            f"{entity_id}: liquidity profile is as_of {profile_stamp.isoformat()}, "
            f"run is as_of {stamp.isoformat()}"
        )

    adv = _number(profile.adv_usd, label=f"{entity_id} adv_usd")
    if adv <= 0.0:
        raise ExecutionInputError(
            f"{entity_id}: adv_usd must be positive, got {adv!r}"
        )

    spread = _number(profile.spread_roll, label=f"{entity_id} spread_roll")
    if spread < 0.0:
        raise ExecutionInputError(
            f"{entity_id}: spread_roll cannot be negative, got {spread!r}"
        )

    bands = profile.capacity_bands
    if not bands:
        raise ExecutionInputError(
            f"{entity_id}: capacity_bands is empty; run `janus liquidity` at this "
            "as_of before simulating"
        )
    if not isinstance(bands, (tuple, list)):
        raise ExecutionInputError(
            f"{entity_id}: capacity_bands must be a sequence of CapacityBand"
        )
    for band in bands:
        if not isinstance(band, CapacityBand):
            raise ExecutionInputError(
                f"{entity_id}: capacity_bands must contain CapacityBand values, "
                f"got {type(band).__name__}"
            )
        if not 0.0 < band.participation_rate <= 1.0:
            raise ExecutionInputError(
                f"{entity_id}: capacity band participation_rate must be in (0, 1], "
                f"got {band.participation_rate!r}"
            )
        impact = _number(
            band.impact_bps,
            label=f"{entity_id} capacity band impact_bps at {band.participation_rate}",
        )
        if impact < 0.0:
            raise ExecutionInputError(
                f"{entity_id}: capacity band impact_bps cannot be negative, got "
                f"{impact!r}"
            )

    return profile


def _select_impact(
    bands: tuple[CapacityBand, ...], participation: float
) -> tuple[float, bool]:
    """Return ``(impact_bps, band_capped)`` for the given participation.

    The band whose participation rate is the smallest one at or above the
    order's participation supplies the impact. When every band is smaller, the
    largest band is used and the row is marked ``band_capped``.
    """

    ordered = sorted(bands, key=lambda band: band.participation_rate)
    for band in ordered:
        if band.participation_rate >= participation:
            return band.impact_bps, False
    return ordered[-1].impact_bps, True


def _fill(order: ExecutionOrder, profile: EntityLiquidity, config: ExecutionConfig) -> ExecutionFill:
    """Simulate one order against one already-validated profile."""

    adv = profile.adv_usd
    requested = float(order.notional_usd)
    raw_participation = requested / adv

    if raw_participation > config.participation_rate:
        filled = config.participation_rate * adv
        truncated = True
        participation = config.participation_rate
    else:
        filled = requested
        truncated = False
        participation = raw_participation

    participation = round(participation, 6)
    unfilled = requested - filled

    half_spread_bps = round(0.5 * profile.spread_roll * _BPS, 6)
    impact_bps, band_capped = _select_impact(profile.capacity_bands, participation)
    impact_bps = round(impact_bps, 6)

    if config.borrow_bps_annual is None:
        borrow_cost = 0.0
    else:
        borrow_cost = (
            filled
            * config.borrow_bps_annual
            / _BPS
            * config.holding_days
            / _DAYS_PER_YEAR
        )

    total_cost = filled * (half_spread_bps + impact_bps) / _BPS + borrow_cost

    return ExecutionFill(
        entity_id=order.entity_id,
        side=order.side,
        requested_notional_usd=round(requested, 6),
        filled_notional_usd=round(filled, 6),
        unfilled_notional_usd=round(unfilled, 6),
        participation=participation,
        half_spread_bps=half_spread_bps,
        impact_bps=impact_bps,
        borrow_cost_usd=round(borrow_cost, 6),
        total_cost_usd=round(total_cost, 6),
        truncated=truncated,
        band_capped=band_capped,
        delisting_flagged=bool(order.delist_flag),
    )


def _assumptions(
    config: ExecutionConfig, orders: Iterable[ExecutionOrder]
) -> tuple[str, ...]:
    """State every non-measured input in a fixed, deterministic order."""

    lines = [
        "cost_model: linear (model, not measured fills)",
        f"participation_cap: {config.participation_rate:.6g} of ADV; excess is unfilled",
        "impact: capacity_bands impact_bps at the first band at or above participation",
    ]
    if config.borrow_bps_annual is None:
        lines.append(
            "borrow: 0.0 (no borrow data source; input assumption, not measured)"
        )
    else:
        lines.append(
            f"borrow: {config.borrow_bps_annual:.6g} bps annual over "
            f"{config.holding_days} days"
        )
    if any(order.delist_flag for order in orders):
        lines.append("delisting: flagged by input, no delisting model")
    lines.append(
        "execution: research simulation over recorded data; no broker, no venue, "
        "no return promise"
    )
    return tuple(lines)


def simulate_execution(
    orders: Iterable[ExecutionOrder],
    profiles: Mapping[str, EntityLiquidity],
    as_of: datetime,
    config: ExecutionConfig,
) -> ExecutionReport:
    """Simulate a batch of orders against as-of liquidity profiles.

    ``orders`` are simulated in the given order and reported sorted by
    ``(entity_id, side)``. Every entity must have a profile stamped at exactly
    ``as_of``; a missing or stale profile raises instead of falling back to a
    zero-cost fill.
    """

    stamp = _aware(as_of, label="as_of")
    if not isinstance(config, ExecutionConfig):
        raise TypeError("config must be an ExecutionConfig")
    if not isinstance(profiles, Mapping):
        raise ExecutionInputError("profiles must be a mapping of entity id to "
                                  "EntityLiquidity")

    batch = list(orders)
    rows: list[ExecutionFill] = []
    for order in batch:
        if not isinstance(order, ExecutionOrder):
            raise ExecutionInputError("orders must contain ExecutionOrder values")
        if order.entity_id not in profiles:
            raise MissingLiquidityProfile(
                f"{order.entity_id}: no liquidity profile supplied for "
                f"as_of {stamp.isoformat()}"
            )
        profile = _validate_profile(order.entity_id, profiles[order.entity_id], stamp)
        rows.append(_fill(order, profile, config))

    rows.sort(key=lambda row: (row.entity_id, row.side))

    filled_total = round(sum((row.filled_notional_usd for row in rows), 0.0), 6)
    unfilled_total = round(sum((row.unfilled_notional_usd for row in rows), 0.0), 6)
    cost_total = round(sum((row.total_cost_usd for row in rows), 0.0), 6)

    return ExecutionReport(
        as_of=stamp,
        rows=tuple(rows),
        no_cost=ExecutionSummary(
            filled_notional_usd=filled_total,
            unfilled_notional_usd=unfilled_total,
            total_cost_usd=0.0,
        ),
        costed=ExecutionSummary(
            filled_notional_usd=filled_total,
            unfilled_notional_usd=unfilled_total,
            total_cost_usd=cost_total,
        ),
        net_filled_notional_usd=round(filled_total - cost_total, 6),
        assumptions=_assumptions(config, batch),
        participation_rate=config.participation_rate,
        borrow_bps_annual=config.borrow_bps_annual,
        cost_model=config.cost_model,
        holding_days=config.holding_days,
    )


__all__ = [
    "EntityLiquidity",
    "ExecutionConfig",
    "ExecutionError",
    "ExecutionFill",
    "ExecutionInputError",
    "ExecutionOrder",
    "ExecutionReport",
    "ExecutionSummary",
    "LINEAR_COST_MODEL",
    "MissingLiquidityProfile",
    "StaleLiquidityInput",
    "simulate_execution",
]
