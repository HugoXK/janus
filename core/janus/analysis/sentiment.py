"""Sentiment features with source credibility and exponential decay.

This module is a pure read over local fixture rows. Nothing here fetches,
scrapes, or calls a feed: a sentiment item is one row of
``(source, published_at, score, credibility)`` and every number below is a read
over rows published at or before ``as_of``.

The three decisions that keep this surface honest:

- **Point-in-time is a filter, not a failure.** A row published after ``as_of``
  did not exist yet and is excluded; it is counted in
  ``coverage["items_dropped_future"]`` so a replay can prove the cut happened.
  The fixture loader applies the same cut before it validates a row, so the CLI
  and this function agree on which rows take part.
- **Decay is filtered before it is arithmetic.** The cut happens before row
  validation, so a credibility tier or score added after ``as_of`` cannot
  retroactively fail a replay. As soon as one weight is subnormal or zero the
  producer rebuilds every weight from a shifted exponent (subtract the smallest
  age), which leaves the ratio between rows unchanged but keeps the mean exact;
  a row that still underflows after the shift is counted in
  ``coverage["items_dropped_aged"]``. Ordinary ranges never take the shift, so
  their output stays bit-identical, and a zero total stays a typed refusal.
  The claim that a lone aged row reports its own score holds on the raw path
  only up to the underflow threshold: at and past it that value survives because
  the shift renormalises the single row to exactly its tier, not because the raw
  weight was still nonzero.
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
from dataclasses import dataclass, replace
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
    if isinstance(item.score, bool):
        # JSON ``true`` is a Python ``True`` and ``float(True)`` is ``1.0``: a
        # boolean would silently become the strongest possible score. It is not
        # a number here, so it is refused by field like every other bad score.
        raise SentimentInputError(
            f"score must be a number, got a boolean ({item.score!r})"
        )
    try:
        score = float(item.score)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SentimentInputError(f"score must be a finite number, got {item.score!r}") from exc
    if not math.isfinite(score):
        raise SentimentInputError(f"score must be a finite number, got {item.score!r}")
    if not MIN_SCORE <= score <= MAX_SCORE:
        raise SentimentInputError(
            f"score must be within [{MIN_SCORE}, {MAX_SCORE}], got {score}"
        )
    # The coercion sticks: a numeric string that passes the range check must
    # reach the weighted sum as a float. Returning the raw item let `"0.5"`
    # pass validation and then raise `TypeError` in `score * weight` (B2).
    return replace(item, score=score)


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


def load_sentiment_items(
    path: str | Path, *, as_of: datetime
) -> list[SentimentItem | Mapping[str, Any]]:
    """Read a JSON list of sentiment rows and apply the ``as_of`` cut.

    A missing file stays a ``FileNotFoundError``; a file that is not decodable
    UTF-8 text is a :class:`SentimentInputError`, the same typed refusal as a
    malformed JSON body, so the CLI keeps its exit-2 contract.

    Rows published at or before ``as_of`` are validated here. A future row is
    carried through uncoerced, so :func:`sentiment_features` counts it in
    ``items_dropped_future`` instead of failing on a field that did not exist at
    ``as_of``; loader and library therefore agree on which rows take part. The
    timestamp is still read on every row, so a naive one is rejected even where
    the row itself would be dropped.
    """

    _require_aware(as_of, "as_of")
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SentimentInputError(f"sentiment fixture is not valid JSON: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SentimentInputError(f"sentiment fixture is not UTF-8 text: {exc}") from exc
    if not isinstance(payload, list):
        raise SentimentInputError("sentiment fixture must be a JSON list of items")
    rows: list[SentimentItem | Mapping[str, Any]] = []
    for raw in payload:
        if _published_at(raw) > as_of:
            # Cut before validation, as in `sentiment_features`: a tier or a
            # score introduced after as_of must not fail a replay of history
            # that predates it. The row is carried raw so the scorer counts it.
            rows.append(raw)
            continue
        rows.append(_coerce_item(raw))
    return rows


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

    used: list[tuple[SentimentItem, float, float]] = []
    dropped_future = 0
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
        used.append((item, weight, age_hours))

    # A total order (not just a stable one) makes the JSON bytes independent of
    # fixture row order: two rows that share a timestamp and a source still sort
    # deterministically, so the weighted sum is added in the same sequence.
    used.sort(
        key=lambda row: (
            row[0].published_at,
            row[0].source,
            row[0].score,
            row[0].credibility,
        )
    )

    scored: list[tuple[SentimentItem, float]] = []
    dropped_aged = 0
    score: float | None
    if used:
        raw_weights = [weight for _, weight, _ in used]
        if min(raw_weights) < sys.float_info.min:
            # At least one weight is subnormal or already underflowed to zero,
            # where the ratio between rows is quantised (a lone row would read
            # 1.0, an aged row would silently weigh nothing). Rebuild every
            # weight from a shifted exponent: subtracting the smallest age
            # divides all weights by one common factor, so the weighted mean is
            # unchanged mathematically, while the reference row weighs exactly
            # its tier and no ratio is built from subnormals. Computing the
            # exponent from age differences (rather than exp(log w_i - max
            # log w)) keeps an exact tier ratio such as social/primary = 0.3
            # exact.
            reference_age = min(age_hours for _, _, age_hours in used)
            shifted = [
                CREDIBILITY_TIERS[item.credibility]
                * 0.5 ** ((age_hours - reference_age) / half_life)
                for item, _, age_hours in used
            ]
            for (item, _, _), weight in zip(used, shifted):
                if weight == 0.0:
                    # Even after the shift this row is below float resolution:
                    # that is what "aged out" means, and it is counted rather
                    # than silently weighed as zero.
                    dropped_aged += 1
                    continue
                scored.append((item, weight))
        else:
            # Ordinary range: the original weights, so output stays byte-for-byte
            # identical to the unshifted formula.
            scored = [(item, weight) for item, weight, _ in used]

        total_weight = sum(weight for _, weight in scored)
        if total_weight == 0.0:
            # Unreachable: the reference row weighs at least the smallest tier.
            # Kept as a typed refusal so a broken invariant can never surface as
            # a ZeroDivisionError traceback.
            raise SentimentInputError(
                "sentiment weights all underflowed to zero; cannot form a weighted mean"
            )
        score = sum(weight * item.score for item, weight in scored) / total_weight
    else:
        score = None

    return {
        # The cut travels with the numbers: a saved payload is otherwise only
        # interpretable next to the command line that produced it.
        "as_of": as_of.isoformat(),
        "sentiment_score": score,
        "sentiment_items": len(scored),
        "sentiment_half_life_hours": half_life,
        "coverage": {
            "items_used": len(scored),
            "items_dropped_future": dropped_future,
            "items_dropped_aged": dropped_aged,
            "sources": sorted({item.source for item, _ in scored}),
        },
    }
