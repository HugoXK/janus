"""Options-implied features read from a stored chain snapshot.

Nothing here fetches or solves: a chain snapshot is an :class:`Observation` of
kind ``option_chain``, and every number below is a read over that one atomic
row. ``implied_vol`` comes from the snapshot, so no Black-Scholes inversion,
risk-free rate, dividend assumption, or pricer version enters the output. The
separate :mod:`janus.analysis.pricing` module backs ``options greeks``.

The three decisions that keep this surface honest:

- **Stale is an error.** ``select_snapshot`` takes the newest row at or before
  ``as_of`` and refuses it when it is older than ``max_age_hours`` against
  ``as_of`` (not wall-clock), so a replay is reproducible and a stale chain is
  never presented as current.
- **A half chain is an error.** A metric whose contract is missing at the strike
  the rule names raises ``InsufficientData`` naming the contract; no neighbour,
  wider tolerance, or ``last`` price is substituted.
- **Everything is auditable.** Each row carries the snapshot id, the
  ``published_at`` it was read at, and the exact strikes the metrics used.

``skew_95_105`` and ``term_slope`` are returned as decimal IV differences
(``0.06`` means six vol points); the CLI renders them in vol points. Moneyness
targets use a ±2.5% strike tolerance and delta-based skew is deliberately out
of scope because it would need the excluded pricer.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from ..memory.models import Observation, ObservationKind

DEFAULT_MAX_AGE_HOURS = 96
# ``timedelta`` holds at most 999,999,999 days; a larger hour count raises
# OverflowError instead of answering the staleness question.
MAX_MAX_AGE_HOURS = timedelta.max.days * 24 + 23
MONEYNESS_TOLERANCE = 0.025
MAX_IMPLIED_VOL = 3.0
RIGHTS = ("call", "put")


class OptionsError(RuntimeError):
    """Base class for a chain that cannot answer the query."""


class InsufficientData(OptionsError):
    """The snapshot does not contain the contract a metric needs."""


class StaleChain(OptionsError):
    """The newest snapshot is older than the documented age limit."""


class DataQualityError(OptionsError):
    """The snapshot is malformed or internally inconsistent."""


@dataclass(frozen=True)
class Contract:
    right: str
    strike: float
    implied_vol: float | None
    bid: float | None
    ask: float | None
    open_interest: float | None


@dataclass(frozen=True)
class Expiry:
    expiry: date
    contracts: tuple[Contract, ...]

    @property
    def strikes(self) -> tuple[float, ...]:
        return tuple(sorted({contract.strike for contract in self.contracts}))


def _as_number(value: Any, *, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataQualityError(f"{where} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise DataQualityError(f"{where} must be finite, got {value!r}")
    return number


def _parse_contract(
    row: Any, *, expiry: str, index: int, validate_implied_vol: bool = True
) -> Contract:
    where = f"contract {index} in expiry {expiry}"
    if not isinstance(row, dict):
        raise DataQualityError(f"{where} must be an object")
    right = row.get("right")
    if right not in RIGHTS:
        raise DataQualityError(f"{where}: right must be 'call' or 'put', got {right!r}")
    strike = _as_number(row.get("strike"), where=f"{where} strike")
    if strike is None or strike <= 0:
        raise DataQualityError(f"{where}: strike must be positive")
    implied_vol = (
        _as_number(row.get("implied_vol"), where=f"{where} implied_vol")
        if validate_implied_vol
        else None
    )
    if implied_vol is not None and not 0.0 <= implied_vol <= MAX_IMPLIED_VOL:
        # A decimal IV above 3.0 is a percentage that was not converted; name it
        # instead of quietly rescaling the number.
        raise DataQualityError(
            f"{where}: implied_vol {implied_vol!r} is outside [0, {MAX_IMPLIED_VOL}]"
        )
    bid = _as_number(row.get("bid"), where=f"{where} bid")
    ask = _as_number(row.get("ask"), where=f"{where} ask")
    open_interest = _as_number(
        row.get("open_interest"), where=f"{where} open_interest"
    )
    return Contract(
        right=str(right),
        strike=strike,
        implied_vol=implied_vol,
        bid=bid,
        ask=ask,
        open_interest=open_interest,
    )


def parse_snapshot(
    snapshot: Observation, *, validate_implied_vol: bool = True
) -> tuple[float, tuple[Expiry, ...]]:
    """Return ``(underlying_price, expiries sorted by date)`` with validation."""

    payload = snapshot.value
    if not isinstance(payload, dict):
        raise DataQualityError(f"snapshot {snapshot.id} value must be an object")
    spot = _as_number(
        payload.get("underlying_price"), where=f"snapshot {snapshot.id} underlying_price"
    )
    if spot is None or spot <= 0:
        raise DataQualityError(f"snapshot {snapshot.id}: underlying_price must be positive")

    rows = payload.get("expiries")
    if not isinstance(rows, list) or not rows:
        raise InsufficientData(f"snapshot {snapshot.id} carries no expiries")

    expiries: list[Expiry] = []
    seen: set[date] = set()
    for position, row in enumerate(rows):
        if not isinstance(row, dict):
            raise DataQualityError(f"expiry {position} in snapshot {snapshot.id} must be an object")
        raw_date = row.get("expiry")
        try:
            expiry_date = date.fromisoformat(str(raw_date))
        except ValueError as exc:
            raise DataQualityError(
                f"expiry {position} in snapshot {snapshot.id}: invalid date {raw_date!r}"
            ) from exc
        if expiry_date in seen:
            raise DataQualityError(f"duplicate expiry {expiry_date.isoformat()} in snapshot {snapshot.id}")
        seen.add(expiry_date)
        contracts = row.get("contracts")
        if not isinstance(contracts, list) or not contracts:
            raise InsufficientData(
                f"expiry {expiry_date.isoformat()} in snapshot {snapshot.id} carries no contracts"
            )
        expiries.append(
            Expiry(
                expiry=expiry_date,
                contracts=tuple(
                    _parse_contract(
                        contract,
                        expiry=expiry_date.isoformat(),
                        index=index,
                        validate_implied_vol=validate_implied_vol,
                    )
                    for index, contract in enumerate(contracts)
                ),
            )
        )
    expiries.sort(key=lambda item: item.expiry)
    return spot, tuple(expiries)


def select_snapshot(
    observations: Iterable[Observation],
    as_of: datetime,
    max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
) -> Observation:
    """The newest chain with ``published_at <= as_of``, or a typed error."""

    if max_age_hours < 0:
        raise ValueError("max_age_hours must be >= 0")
    if max_age_hours > MAX_MAX_AGE_HOURS:
        raise OptionsError(
            f"max_age_hours {max_age_hours} exceeds {MAX_MAX_AGE_HOURS}"
        )
    chains = [
        observation
        for observation in observations
        if observation.kind == ObservationKind.option_chain
        and observation.published_at <= as_of
    ]
    if not chains:
        raise InsufficientData(
            f"no option chain at or before {as_of.isoformat()}"
        )
    # Identity is the tie-break, so store or caller order cannot change the pick.
    snapshot = max(chains, key=lambda item: (item.published_at, item.id))
    age = as_of - snapshot.published_at
    if age > timedelta(hours=max_age_hours):
        hours = age.total_seconds() / 3600.0
        raise StaleChain(
            f"stale option chain {snapshot.id}: published "
            f"{snapshot.published_at.isoformat()}, {hours:.2f}h before as_of "
            f"(max {max_age_hours}h)"
        )
    return snapshot


def _nearest(
    expiry: Expiry,
    right: str,
    target: float,
    *,
    tolerance: float | None = None,
) -> Contract:
    """The contract of ``right`` nearest ``target``; ties choose the lower strike."""

    candidates = [
        contract
        for contract in expiry.contracts
        if contract.right == right and contract.strike > 0
    ]
    if not candidates:
        raise InsufficientData(
            f"no {right} strike at expiry {expiry.expiry.isoformat()}"
        )
    if tolerance is not None:
        candidates = [
            contract
            for contract in candidates
            if abs(contract.strike / target - 1.0) <= tolerance + 1e-12
        ]
        if not candidates:
            raise InsufficientData(
                f"no {right} strike within {tolerance * 100:.1f}% of {target:.2f} "
                f"at expiry {expiry.expiry.isoformat()}"
            )
    return min(candidates, key=lambda contract: (abs(contract.strike - target), contract.strike))


def _implied_vol(contract: Contract, *, expiry: date) -> float:
    if contract.implied_vol is None:
        raise InsufficientData(
            f"no {contract.right} implied_vol at strike {contract.strike:.1f} "
            f"expiry {expiry.isoformat()}"
        )
    return contract.implied_vol


def _atm(expiry: Expiry, spot: float) -> tuple[float, float, dict[str, float]]:
    """The strike shared by both rights nearest spot; lower strike wins ties."""

    calls = {contract.strike: contract for contract in expiry.contracts if contract.right == "call"}
    puts = {contract.strike: contract for contract in expiry.contracts if contract.right == "put"}
    shared = sorted(set(calls) & set(puts))
    if not shared:
        raise InsufficientData(
            f"no strike carries both a call and a put at expiry {expiry.expiry.isoformat()}"
        )
    strike = min(shared, key=lambda item: (abs(item - spot), item))
    call_iv = _implied_vol(calls[strike], expiry=expiry.expiry)
    put_iv = _implied_vol(puts[strike], expiry=expiry.expiry)
    return strike, (call_iv + put_iv) / 2.0, {"atm": strike}


def _skew_strikes(expiry: Expiry, spot: float) -> tuple[Contract, Contract, dict[str, float]]:
    low = _nearest(expiry, "call", spot * 0.95, tolerance=MONEYNESS_TOLERANCE)
    high = _nearest(expiry, "call", spot * 1.05, tolerance=MONEYNESS_TOLERANCE)
    return low, high, {"skew_low": low.strike, "skew_high": high.strike}


def _put_call_oi(expiry: Expiry) -> float:
    calls = 0.0
    puts = 0.0
    for contract in expiry.contracts:
        if contract.open_interest is None:
            raise InsufficientData(
                f"no {contract.right} open_interest at strike {contract.strike:.1f} "
                f"expiry {expiry.expiry.isoformat()}"
            )
        if contract.open_interest < 0:
            raise DataQualityError(
                f"negative open_interest at {contract.right} {contract.strike:.1f} "
                f"expiry {expiry.expiry.isoformat()}"
            )
        if contract.right == "call":
            calls += contract.open_interest
        else:
            puts += contract.open_interest
    if calls == 0:
        raise DataQualityError(
            f"zero call open_interest at expiry {expiry.expiry.isoformat()}"
        )
    return puts / calls


def _mid(contract: Contract, expiry: date) -> float:
    if contract.bid is None or contract.ask is None:
        raise InsufficientData(
            f"missing {'bid' if contract.bid is None else 'ask'} at "
            f"{contract.right} {contract.strike:.1f} expiry {expiry.isoformat()}"
        )
    if contract.bid > contract.ask:
        raise DataQualityError(
            f"crossed quote at {contract.right} {contract.strike:.1f} "
            f"expiry {expiry.isoformat()}: bid {contract.bid:.4g} > ask {contract.ask:.4g}"
        )
    return (contract.bid + contract.ask) / 2.0


def _implied_move(expiry: Expiry, atm_strike: float, spot: float) -> float:
    matches = {
        contract.right: contract
        for contract in expiry.contracts
        if contract.strike == atm_strike and contract.right in RIGHTS
    }
    for right in RIGHTS:
        if right not in matches:
            raise InsufficientData(
                f"no {right} at strike {atm_strike:.1f} expiry {expiry.expiry.isoformat()}"
            )
    return (
        _mid(matches["call"], expiry.expiry) + _mid(matches["put"], expiry.expiry)
    ) / spot


def implied_features(snapshot: Observation) -> dict[str, Any]:
    """Every metric for this snapshot, with provenance and used strikes."""

    spot, expiries = parse_snapshot(snapshot)
    if not any(
        contract.implied_vol is not None
        for expiry in expiries
        for contract in expiry.contracts
    ):
        raise InsufficientData("snapshot carries no implied_vol")

    snapshot_id = snapshot.snapshot_id or snapshot.id
    published_at = snapshot.published_at.isoformat()
    rows: list[dict[str, Any]] = []
    for expiry in expiries:
        atm_strike, atm_iv, atm_used = _atm(expiry, spot)
        low, high, skew_used = _skew_strikes(expiry, spot)
        strikes_used = {**atm_used, **skew_used}
        rows.append(
            {
                "expiry": expiry.expiry.isoformat(),
                "atm_iv": atm_iv,
                "skew_95_105": _implied_vol(low, expiry=expiry.expiry)
                - _implied_vol(high, expiry=expiry.expiry),
                "put_call_oi": _put_call_oi(expiry),
                "implied_move_pct": _implied_move(expiry, atm_strike, spot),
                "contracts": len(expiry.contracts),
                "snapshot_id": snapshot_id,
                "observation_id": snapshot.id,
                "published_at": published_at,
                "strikes_used": strikes_used,
                "expiries_used": [expiry.expiry.isoformat()],
            }
        )

    term_slope: float | None = None
    term_note: str | None = None
    front = rows[0]["expiry"]
    back: str | None = None
    if len(rows) > 1:
        back = rows[-1]["expiry"]
        term_slope = rows[0]["atm_iv"] - rows[-1]["atm_iv"]
    else:
        term_note = "insufficient data — fewer than two expiries"

    all_contracts = [contract for expiry in expiries for contract in expiry.contracts]
    calls = sum(
        contract.open_interest or 0.0
        for contract in all_contracts
        if contract.right == "call"
    )
    puts = sum(
        contract.open_interest or 0.0
        for contract in all_contracts
        if contract.right == "put"
    )
    if calls == 0:
        raise DataQualityError("zero call open_interest in snapshot")

    summary = {
        "term_slope": term_slope,
        "term_slope_note": term_note,
        "front": front,
        "back": back,
        "put_call_oi": puts / calls,
        "snapshot_id": snapshot_id,
        "observation_id": snapshot.id,
        "published_at": published_at,
        "strikes_used": {
            "atm": [row["strikes_used"]["atm"] for row in rows],
            "skew_low": [row["strikes_used"]["skew_low"] for row in rows],
            "skew_high": [row["strikes_used"]["skew_high"] for row in rows],
        },
        "expiries_used": [row["expiry"] for row in rows],
    }
    return {
        "snapshot_id": snapshot_id,
        "observation_id": snapshot.id,
        "published_at": published_at,
        "underlying_price": spot,
        "expiries": rows,
        "summary": summary,
    }
