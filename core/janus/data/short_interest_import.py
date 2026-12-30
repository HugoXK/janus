"""Validate one fixture-shaped short-interest JSON document before storing it."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..memory.entities import EntityIdError, check_entity_id
from ..memory.models import Observation, ObservationKind


class ShortInterestImportError(ValueError):
    """The input document is not a valid short-interest snapshot."""


# Shares must fit a signed 64-bit integer so a stored row can always be
# converted to a finite float ratio (shares / float_shares) on read.
MAX_SHORT_INTEREST_SHARES = (1 << 63) - 1


def _int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ShortInterestImportError(f"{field} must be a positive integer, got {value!r}")
    if value > MAX_SHORT_INTEREST_SHARES:
        raise ShortInterestImportError(
            f"{field} must be <= {MAX_SHORT_INTEREST_SHARES}, got {value!r}"
        )
    return value


def _number(value: Any, field: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ShortInterestImportError(f"{field} must be a finite number, got {value!r}")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ShortInterestImportError(f"{field} must be a finite number, got {value!r}")
    if value <= 0:
        raise ShortInterestImportError(f"{field} must be positive, got {value!r}")
    return value


def _timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ShortInterestImportError(f"{field} must be a timezone-aware ISO timestamp")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ShortInterestImportError(f"{field} must be a timezone-aware ISO timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ShortInterestImportError(f"{field} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _value(raw: Any) -> tuple[date, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise ShortInterestImportError("value must be an object")
    text = raw.get("settlement_date")
    try:
        settlement = date.fromisoformat(text) if isinstance(text, str) else None
    except ValueError:
        settlement = None
    if settlement is None:
        raise ShortInterestImportError("value.settlement_date must be an ISO date")
    _int(raw.get("short_interest_shares"), "value.short_interest_shares")
    _int(raw.get("float_shares"), "value.float_shares")
    _number(raw.get("days_to_cover"), "value.days_to_cover")
    return settlement, raw


def load_short_interest(source: Path, *, source_override: str | None = None) -> Observation:
    """Read and validate one fixture-shaped short-interest snapshot, without writing."""

    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ShortInterestImportError(f"input cannot be read: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ShortInterestImportError(f"input is not valid UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ShortInterestImportError(f"input is not valid JSON: {exc}") from exc
    except ValueError as exc:
        # CPython raises ValueError (not JSONDecodeError) for an integer
        # literal beyond its digit limit; fail closed like malformed JSON.
        raise ShortInterestImportError(f"input is not valid JSON: {exc}") from exc
    except RecursionError as exc:
        raise ShortInterestImportError("input is not valid JSON: nesting is too deep") from exc
    if not isinstance(document, dict):
        raise ShortInterestImportError("input must be a JSON object")
    if document.get("kind") != "short_interest":
        raise ShortInterestImportError(
            f"kind must be 'short_interest', got {document.get('kind')!r}"
        )
    try:
        entity_id = check_entity_id(document.get("entity_id"))
    except EntityIdError as exc:
        raise ShortInterestImportError(f"entity_id: {exc}") from exc
    published_at = _timestamp(document.get("published_at"), "published_at")
    observed_at = _timestamp(document.get("observed_at"), "observed_at")
    settlement, value = _value(document.get("value"))
    if settlement > published_at.date():
        raise ShortInterestImportError(
            f"value.settlement_date {settlement.isoformat()} is after the "
            f"published_at UTC date {published_at.date().isoformat()}"
        )
    expected_id = f"short_interest:{entity_id}:{settlement.isoformat()}"
    if document.get("id") != expected_id:
        raise ShortInterestImportError(f"id must be {expected_id!r}, got {document.get('id')!r}")
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    expected_hash = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if document.get("raw_hash") != expected_hash:
        raise ShortInterestImportError(
            f"raw_hash for id {expected_id!r} must equal {expected_hash!r}, "
            f"got {document.get('raw_hash')!r}"
        )
    source_name = source_override if source_override is not None else document.get("source")
    if not isinstance(source_name, str) or not source_name.strip():
        raise ShortInterestImportError("source must be a non-empty string, or pass --source")
    return Observation(
        id=expected_id, entity_id=entity_id, kind=ObservationKind.short_interest,
        source=source_name, published_at=published_at, observed_at=observed_at,
        value=value, raw_hash=expected_hash,
    )
