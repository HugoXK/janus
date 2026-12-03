"""Sentiment features with source credibility and exponential decay.

This module is a pure read over local fixture rows. Nothing here fetches,
scrapes, or calls a feed: a sentiment item is one row of
``(source, published_at, score, credibility)`` and every number below is a read
over rows published at or before ``as_of``.

The three decisions that keep this surface honest:

- **Point-in-time is a filter, not a failure.** A row published after ``as_of``
  did not exist yet and is excluded; it is counted in
  ``coverage["items_dropped_future"]`` so a replay can prove the cut happened.
- **Decay is filtered before it is arithmetic.** The cut happens before row
  validation, so a credibility tier or score added after ``as_of`` cannot
  retroactively fail a replay. A row whose decay weight underflows to zero is
  counted in ``coverage["items_dropped_aged"]`` instead of being divided by,
  and weights that fall into the denormal range are renormalised on the largest
  one so their ratio survives.
- **"No data" is not "measured zero".** No usable row yields
  ``sentiment_score = None`` with ``coverage["items_used"] == 0``; a single row
  whose score is ``0.0`` yields ``0.0``. A downstream model can tell them apart.
- **Credibility and age are one weight.** ``w = credibility * 0.5 ** (age_hours
  / half_life_hours)``; the score is the weight-weighted mean. The half-life is
  configuration, defaulting to 24 hours, and is echoed in the output.

The credibility tiers are the closed set from the card — ``primary``,
``secondary``, ``social``. A new tier must ship with its own test; an unknown
tier raises :class:`UnknownCredibilityTier` instead of being defaulted.
"""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

CREDIBILITY_TIERS: dict[str, float] = {"primary": 1.0, "secondary": 0.6, "social": 0.3}
DEFAULT_HALF_LIFE_HOURS = 24.0
MIN_SCORE = -1.0
MAX_SCORE = 1.0


class SentimentInputError(ValueError):
    """A sentiment row or option that the producer refuses to interpret."""


class UnknownCredibilityTier(SentimentInputError):
    """An unrecognised credibility tier; the message names the tier and the set."""

    def __init__(self, tier: object, known_tiers: Iterable[str] = CREDIBILITY_TIERS) -> None:
        self.tier = tier
        self.known_tiers = tuple(sorted(known_tiers))
        super().__init__(
            f"unknown credibility tier {tier!r}; known tiers are "
            + ", ".join(self.known_tiers)
        )


@dataclass(frozen=True)
class SentimentItem:
    """One dated, sourced sentiment observation."""

    source: str
    published_at: datetime
    score: float
    credibility: str


def _require_aware(value: Any, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise SentimentInputError(
            f"{field} must be a datetime, got {type(value).__name__}"
        )
    if value.tzinfo is None:
        raise SentimentInputError(
            f"{field} must be a timezone-aware datetime; a naive timestamp is ambiguous"
        )
    return value


def _coerce_item(raw: SentimentItem | Mapping[str, Any]) -> SentimentItem:
    if isinstance(raw, SentimentItem):
        item = raw
    elif isinstance(raw, Mapping):
        missing = [key for key in ("source", "published_at", "score", "credibility")
                   if key not in raw]
        if missing:
            raise SentimentInputError(
                "sentiment item is missing required field(s): " + ", ".join(sorted(missing))
            )
        published_at = raw["published_at"]
        if isinstance(published_at, str):
            try:
                published_at = datetime.fromisoformat(published_at)
            except ValueError as exc:
                raise SentimentInputError(
                    f"published_at is not an ISO timestamp: {raw['published_at']!r}"
                ) from exc
        item = SentimentItem(
            source=raw["source"],
            published_at=published_at,
            score=raw["score"],
            credibility=raw["credibility"],
        )
    else:
        raise SentimentInputError(
            f"sentiment item must be SentimentItem or mapping, got {type(raw).__name__}"
        )

    _require_aware(item.published_at, "published_at")
    if not isinstance(item.source, str) or not item.source:
        raise SentimentInputError("source must be a non-empty string")
    if not isinstance(item.credibility, str) or item.credibility not in CREDIBILITY_TIERS:
        # Membership alone would raise TypeError for an unhashable value such as
        # ["primary"]; the tier check stays typed for every wrong shape.
        raise UnknownCredibilityTier(item.credibility)
    try:
        score = float(item.score)
    except (TypeError, ValueError) as exc:
        raise SentimentInputError(f"score must be a finite number, got {item.score!r}") from exc
    if not math.isfinite(score):
        raise SentimentInputError(f"score must be a finite number, got {item.score!r}")
    if not MIN_SCORE <= score <= MAX_SCORE:
        raise SentimentInputError(
            f"score must be within [{MIN_SCORE}, {MAX_SCORE}], got {score}"
        )
    return item


def _published_at(raw: SentimentItem | Mapping[str, Any]) -> datetime:
    """Read only the timestamp of a row, ahead of the point-in-time cut.

    Every row has its timestamp parsed and validated, because the timestamp
    itself decides participation; the remaining fields are validated by
    :func:`_coerce_item` only for rows that take part in the score.
    """

    if isinstance(raw, SentimentItem):
        value: Any = raw.published_at
    elif isinstance(raw, Mapping):
        if "published_at" not in raw:
            raise SentimentInputError(
                "sentiment item is missing required field(s): published_at"
            )
        value = raw["published_at"]
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError as exc:
                raise SentimentInputError(
                    f"published_at is not an ISO timestamp: {raw['published_at']!r}"
                ) from exc
    else:
        raise SentimentInputError(
            f"sentiment item must be SentimentItem or mapping, got {type(raw).__name__}"
        )
    return _require_aware(value, "published_at")


def load_sentiment_items(path: str | Path) -> list[SentimentItem]:
    """Read a JSON list of sentiment rows; a missing file stays a ``FileNotFoundError``."""

    try:
        payload = json.loads(Path(path).read_text())
    except json.JSONDecodeError as exc:
        raise SentimentInputError(f"sentiment fixture is not valid JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise SentimentInputError("sentiment fixture must be a JSON list of items")
    return [_coerce_item(row) for row in payload]


def sentiment_features(
    items: Iterable[SentimentItem | Mapping[str, Any]],
    *,
    as_of: datetime,
    half_life_hours: float = DEFAULT_HALF_LIFE_HOURS,
) -> dict[str, Any]:
    """Return the weighted sentiment score over rows published at or before ``as_of``."""

    _require_aware(as_of, "as_of")
    try:
        half_life = float(half_life_hours)
    except (TypeError, ValueError) as exc:
        raise SentimentInputError(
            f"half_life_hours must be a positive finite number, got {half_life_hours!r}"
        ) from exc
    if not math.isfinite(half_life) or half_life <= 0:
        raise SentimentInputError(
            f"half_life_hours must be a positive finite number, got {half_life_hours!r}"
        )

    used: list[tuple[SentimentItem, float]] = []
    dropped_future = 0
    dropped_aged = 0
    for raw in items:
        # Participation is decided by published_at, so it is read on every row;
        # a naive timestamp stays an error even on a row that would be dropped.
        published_at = _published_at(raw)
        if published_at > as_of:
            # Cut before validation: a tier or score introduced after as_of must
            # not retroactively break a replay of history that predates it.
            dropped_future += 1
            continue
        item = _coerce_item(raw)
        age_hours = (as_of - item.published_at).total_seconds() / 3600.0
        weight = CREDIBILITY_TIERS[item.credibility] * 0.5 ** (age_hours / half_life)
        if weight == 0.0:
            # 0.5 ** ratio underflowed to zero. That row is aged out, not a row
            # with weight zero: counting it keeps Σw > 0 and the mean defined.
            dropped_aged += 1
            continue
        used.append((item, weight))

    # A total order (not just a stable one) makes the JSON bytes independent of
    # fixture row order: two rows that share a timestamp and a source still sort
    # deterministically, so the weighted sum is added in the same sequence.
    used.sort(
        key=lambda pair: (
            pair[0].published_at,
            pair[0].source,
            pair[0].score,
            pair[0].credibility,
        )
    )

    score: float | None
    if used:
        weights = [weight for _, weight in used]
        if min(weights) < sys.float_info.min:
            # At least one weight is denormal, where w·score / Σw loses the
            # ratio between rows (a lone row would report score = 1.0). Shift
            # into log space and normalise on the largest weight; the shifted
            # weights stay ordered and the maximum is exactly 1.0, so Σw >= 1.
            logs = [math.log(weight) for weight in weights]
            top = max(logs)
            weights = [math.exp(value - top) for value in logs]
        total_weight = sum(weights)
        score = (
            sum(weight * item.score for (item, _), weight in zip(used, weights))
            / total_weight
        )
    else:
        score = None

    return {
        "sentiment_score": score,
        "sentiment_items": len(used),
        "sentiment_half_life_hours": half_life,
        "coverage": {
            "items_used": len(used),
            "items_dropped_future": dropped_future,
            "items_dropped_aged": dropped_aged,
            "sources": sorted({item.source for item, _ in used}),
        },
    }
