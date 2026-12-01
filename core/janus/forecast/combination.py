"""Calibration-weighted forecast combination with a diversity cap (#133).

A stack is only reproducible if its weights are a deterministic function of
settled evidence and its cap is visible. This module combines live forecasts by
inverse-Brier weights computed from outcomes resolved at or before ``as_of``,
caps any single member's weight, and refuses a stack that cannot satisfy the cap
or the minimum member count.

The combination is a weighted probability, not a new prediction: it does not
write to the ledger, and it cites every member forecast it used. There is no
execution path and no claim that a combined probability is profitable.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

COMBINATION_VERSION = "stack-v1"

DEFAULT_MAX_WEIGHT = 0.5
DEFAULT_MIN_MEMBERS = 2
DEFAULT_MIN_HISTORY = 10
DEFAULT_BRIER_FLOOR = 0.01


class CombinationError(ValueError):
    """Base class for forecast-combination failures."""


class InvalidCombinationInput(CombinationError):
    """A member, outcome, option, or timestamp is malformed."""


class InsufficientCombinationHistory(CombinationError):
    """A member does not have enough settled outcomes to earn a weight."""


class InsufficientDiversity(CombinationError):
    """The requested cap or member count cannot produce a valid stack."""


def _aware(value: Optional[datetime], label: str) -> datetime:
    if value is None or value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise InvalidCombinationInput(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _probability(value: float, label: str) -> float:
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise InvalidCombinationInput(f"{label} must be in [0, 1]")
    return number


@dataclass(frozen=True)
class MemberForecast:
    """One live forecast entering the stack."""

    member: str
    probability: float
    as_of: datetime
    horizon: str = ""
    prediction_id: str = ""

    def __post_init__(self) -> None:
        if not self.member:
            raise InvalidCombinationInput("member must be a non-empty name")
        _probability(self.probability, f"member {self.member} probability")
        _aware(self.as_of, f"member {self.member} as_of")


@dataclass(frozen=True)
class MemberOutcome:
    """One settled forecast used to estimate a member's Brier score."""

    member: str
    probability: float
    outcome: int
    resolved_at: datetime
    prediction_id: str = ""

    def __post_init__(self) -> None:
        if not self.member:
            raise InvalidCombinationInput("member must be a non-empty name")
        _probability(self.probability, f"member {self.member} probability")
        if self.outcome not in (0, 1):
            raise InvalidCombinationInput("outcome must be 0 or 1")
        _aware(self.resolved_at, f"member {self.member} resolved_at")


@dataclass(frozen=True)
class MemberWeight:
    member: str
    probability: float
    weight: float
    brier: float
    samples: int
    capped: bool
    prediction_id: str = ""

    @property
    def contribution(self) -> float:
        return self.weight * self.probability

    def to_dict(self) -> dict[str, Any]:
        return {
            "member": self.member,
            "prediction_id": self.prediction_id,
            "probability": self.probability,
            "weight": self.weight,
            "contribution": self.contribution,
            "brier": self.brier,
            "samples": self.samples,
            "capped": self.capped,
        }


@dataclass(frozen=True)
class CombinedForecast:
    as_of: datetime
    probability: float
    weights: tuple[MemberWeight, ...]
    effective_members: float
    max_weight: float
    min_members: int
    min_history: int
    brier_floor: float
    provenance: tuple[str, ...] = ()
    version: str = COMBINATION_VERSION
    digest: str = ""
    limitations: tuple[str, ...] = (
        "weights come from settled Brier scores pooled across the member's "
        "forecasts; they are not a claim of out-of-sample skill",
        "a weighted probability is not a new prediction and is not written to "
        "the ledger",
        "the cap limits concentration, not correlation between members",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "as_of": self.as_of.isoformat(),
            "probability": self.probability,
            "effective_members": self.effective_members,
            "digest": self.digest,
            "config": {
                "max_weight": self.max_weight,
                "min_members": self.min_members,
                "min_history": self.min_history,
                "brier_floor": self.brier_floor,
            },
            "members": [weight.to_dict() for weight in self.weights],
            "provenance": {"prediction_ids": list(self.provenance)},
            "limitations": list(self.limitations),
        }


def _capped_weights(
    brier: dict[str, float],
    *,
    max_weight: float,
    brier_floor: float,
) -> tuple[dict[str, float], set[str]]:
    members = sorted(brier)
    raw = {
        member: 1.0 / max(float(brier[member]), brier_floor) for member in members
    }
    total = sum(raw.values())
    if total <= 0.0 or not math.isfinite(total):
        raise InvalidCombinationInput("member Brier scores produced no finite weight")
    weights = {member: raw[member] / total for member in members}

    capped: set[str] = set()
    while True:
        over = [
            member
            for member in members
            if member not in capped and weights[member] > max_weight + 1e-12
        ]
        if not over:
            break
        for member in over:
            capped.add(member)
            weights[member] = max_weight
        free = [member for member in members if member not in capped]
        remaining = 1.0 - max_weight * len(capped)
        if not free:
            if remaining > 1e-9:
                raise InsufficientDiversity(
                    f"cannot spend the remaining weight {remaining:.4f} under "
                    f"max_weight={max_weight}"
                )
            break
        free_total = sum(raw[member] for member in free)
        if free_total <= 0.0:
            raise InsufficientDiversity("no uncapped member can absorb the remainder")
        for member in free:
            weights[member] = remaining * raw[member] / free_total

    if any(weight <= 0.0 for weight in weights.values()):
        raise InsufficientDiversity("a stack member received zero weight")
    return {member: float(weights[member]) for member in members}, capped


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def combine_forecasts(
    members: Iterable[MemberForecast],
    history: Iterable[MemberOutcome],
    *,
    as_of: datetime,
    max_weight: float = DEFAULT_MAX_WEIGHT,
    min_members: int = DEFAULT_MIN_MEMBERS,
    min_history: int = DEFAULT_MIN_HISTORY,
    brier_floor: float = DEFAULT_BRIER_FLOOR,
) -> CombinedForecast:
    """Combine live member forecasts with inverse-Brier weights.

    Only ``history`` rows resolved at or before ``as_of`` count. Every member
    must have at least ``min_history`` such rows; a member whose forecast is
    later than ``as_of`` is a look-ahead and is rejected.
    """

    stamp = _aware(as_of, "as_of")
    history_rows = tuple(history)
    cap = float(max_weight)
    if not math.isfinite(cap) or not 0.0 < cap <= 1.0:
        raise InvalidCombinationInput("max_weight must be in (0, 1]")
    minimum_members = int(min_members)
    if minimum_members < 1:
        raise InvalidCombinationInput("min_members must be positive")
    minimum_history = int(min_history)
    if minimum_history < 1:
        raise InvalidCombinationInput("min_history must be positive")
    floor = float(brier_floor)
    if not math.isfinite(floor) or floor <= 0.0:
        raise InvalidCombinationInput("brier_floor must be a positive finite number")

    chosen: dict[str, MemberForecast] = {}
    for forecast in members:
        if forecast.as_of.astimezone(timezone.utc) > stamp:
            raise InvalidCombinationInput(
                f"member {forecast.member} forecast is after as_of: "
                f"{forecast.as_of.isoformat()} > {stamp.isoformat()}"
            )
        if forecast.member in chosen:
            first = chosen[forecast.member]
            raise InvalidCombinationInput(
                f"duplicate member in stack: {forecast.member} "
                f"(predictions {first.prediction_id or '<unknown>'} and "
                f"{forecast.prediction_id or '<unknown>'})"
            )
        chosen[forecast.member] = forecast

    if len(chosen) < max(minimum_members, 1):
        raise InsufficientDiversity(
            f"{len(chosen)} members; need at least {minimum_members}"
        )
    if cap * len(chosen) < 1.0 - 1e-12:
        raise InsufficientDiversity(
            f"max_weight={cap} cannot give every one of {len(chosen)} members a "
            "positive weight"
        )

    brier: dict[str, float] = {}
    counts: dict[str, int] = {}
    for name in chosen:
        rows = [
            outcome
            for outcome in history_rows
            if outcome.member == name
            and outcome.resolved_at.astimezone(timezone.utc) <= stamp
        ]
        counts[name] = len(rows)
        if len(rows) < minimum_history:
            raise InsufficientCombinationHistory(
                f"member {name} has {len(rows)} settled outcomes; "
                f"need at least {minimum_history}"
            )
        brier[name] = sum(
            (row.probability - row.outcome) ** 2 for row in rows
        ) / len(rows)

    weights, capped = _capped_weights(brier, max_weight=cap, brier_floor=floor)
    member_weights = tuple(
        MemberWeight(
            member=name,
            probability=chosen[name].probability,
            weight=weights[name],
            brier=brier[name],
            samples=counts[name],
            capped=name in capped,
            prediction_id=chosen[name].prediction_id,
        )
        for name in sorted(chosen)
    )
    probability = sum(weight.contribution for weight in member_weights)
    effective = 1.0 / sum(weight.weight**2 for weight in member_weights)

    payload = {
        "version": COMBINATION_VERSION,
        "as_of": stamp.isoformat(),
        "probability": round(probability, 12),
        "config": {
            "max_weight": round(cap, 12),
            "min_members": minimum_members,
            "min_history": minimum_history,
            "brier_floor": round(floor, 12),
        },
        "members": [
            {
                "member": weight.member,
                "probability": round(weight.probability, 12),
                "weight": round(weight.weight, 12),
                "brier": round(weight.brier, 12),
                "samples": weight.samples,
            }
            for weight in member_weights
        ],
    }
    return CombinedForecast(
        as_of=stamp,
        probability=probability,
        weights=member_weights,
        effective_members=effective,
        max_weight=cap,
        min_members=minimum_members,
        min_history=minimum_history,
        brier_floor=floor,
        provenance=tuple(
            chosen[member].prediction_id for member in sorted(chosen)
        ),
        digest=_digest(payload),
    )
