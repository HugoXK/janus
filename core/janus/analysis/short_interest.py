"""Read a stored short-interest snapshot at an explicit as-of cut.

The reader takes the newest stored ``short_interest`` row with
``published_at <= as_of`` (ties broken by observation id), refuses a snapshot
older than ``max_age_days`` against ``as_of`` rather than wall clock, and
returns only numbers decoded from that one row. Missing data and undecodable
rows are typed errors; nothing is back-filled.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from ..data.short_interest_import import MAX_SHORT_INTEREST_SHARES
from ..memory.models import Observation, ObservationKind

DEFAULT_MAX_AGE_DAYS = 30
MAX_AGE_DAYS_LIMIT = timedelta.max.days


class ShortInterestError(RuntimeError):
    """Base class for a short-interest read that cannot answer."""


class ShortInterestInsufficient(ShortInterestError):
    """No short-interest observation exists at or before the cut."""


class ShortInterestStale(ShortInterestError):
    """The newest snapshot is older than the documented age limit."""


class ShortInterestDataError(ShortInterestError):
    """A stored short-interest row cannot be decoded into the four fields."""


def _decode(observation: Observation) -> tuple[date, int, int, int | float]:
    where = f"short_interest observation {observation.id!r}"
    value = observation.value
    if not isinstance(value, dict):
        raise ShortInterestDataError(f"{where}: value must be an object")
    text = value.get("settlement_date")
    try:
        settlement = date.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        settlement = None
    if settlement is None:
        raise ShortInterestDataError(f"{where}: value.settlement_date must be an ISO date")
    shares = value.get("short_interest_shares")
    if (
        isinstance(shares, bool)
        or not isinstance(shares, int)
        or shares <= 0
        or shares > MAX_SHORT_INTEREST_SHARES
    ):
        raise ShortInterestDataError(
            f"{where}: value.short_interest_shares must be a positive integer <= "
            f"{MAX_SHORT_INTEREST_SHARES}, got {shares!r}"
        )
    float_shares = value.get("float_shares")
    if (
        isinstance(float_shares, bool)
        or not isinstance(float_shares, int)
        or float_shares <= 0
        or float_shares > MAX_SHORT_INTEREST_SHARES
    ):
        raise ShortInterestDataError(
            f"{where}: value.float_shares must be a positive integer <= "
            f"{MAX_SHORT_INTEREST_SHARES}, got {float_shares!r}"
        )
    days_to_cover = value.get("days_to_cover")
    if isinstance(days_to_cover, bool) or not isinstance(days_to_cover, (int, float)):
        raise ShortInterestDataError(
            f"{where}: value.days_to_cover must be a finite number, got {days_to_cover!r}"
        )
    try:
        finite = math.isfinite(days_to_cover)
    except OverflowError:
        finite = False
    if not finite or days_to_cover <= 0:
        raise ShortInterestDataError(
            f"{where}: value.days_to_cover must be a finite number > 0, got {days_to_cover!r}"
        )
    return settlement, shares, float_shares, days_to_cover


def short_interest_features(
    observations: Iterable[Observation],
    *,
    entity_id: str,
    as_of: datetime,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> dict[str, Any]:
    """Return the documented snapshot payload for the newest row at ``as_of``."""

    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if (
        isinstance(max_age_days, bool)
        or not isinstance(max_age_days, int)
        or not 0 <= max_age_days <= MAX_AGE_DAYS_LIMIT
    ):
        raise ValueError(
            f"max_age_days must be an integer between 0 and {MAX_AGE_DAYS_LIMIT}"
        )
    rows = [
        observation
        for observation in observations
        if observation.kind == ObservationKind.short_interest
        and observation.published_at <= as_of
    ]
    if not rows:
        raise ShortInterestInsufficient(
            f"no short_interest observation for {entity_id} at or before {as_of.isoformat()}"
        )
    # Identity is the tie-break, so store or insertion order cannot change the pick.
    chosen = max(rows, key=lambda item: (item.published_at, item.id))
    age = as_of - chosen.published_at
    if age > timedelta(days=max_age_days):
        days = age.total_seconds() / 86400.0
        raise ShortInterestStale(
            f"stale short_interest observation {chosen.id}: published "
            f"{chosen.published_at.isoformat()}, age {days:.2f} days at as_of "
            f"{as_of.isoformat()} (max {max_age_days} days)"
        )
    settlement, shares, float_shares, days_to_cover = _decode(chosen)
    return {
        "as_of": as_of.isoformat(),
        "observation_id": chosen.id,
        "published_at": chosen.published_at.isoformat(),
        "settlement_date": settlement.isoformat(),
        "short_interest_shares": shares,
        "float_shares": float_shares,
        "short_interest_pct": shares / float_shares,
        "days_to_cover": days_to_cover,
        "age_days": age.total_seconds() / 86400.0,
    }
