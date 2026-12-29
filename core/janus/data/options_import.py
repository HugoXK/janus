"""Validate one fixture-shaped option-chain JSON document before storing it."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..memory.entities import EntityIdError, check_entity_id
from ..memory.models import Observation, ObservationKind

RIGHTS = ("call", "put")


class OptionImportError(ValueError):
    """The input document is not a valid option-chain snapshot."""


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OptionImportError(f"{field} must be a finite number, got {value!r}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise OptionImportError(f"{field} must be a finite number, got {value!r}") from exc
    if not math.isfinite(number):
        raise OptionImportError(f"{field} must be a finite number, got {value!r}")
    return number


def _timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise OptionImportError(f"{field} must be a timezone-aware ISO timestamp")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise OptionImportError(f"{field} must be a timezone-aware ISO timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise OptionImportError(f"{field} must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _validate_value(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise OptionImportError("value must be an object")
    if _finite(value.get("underlying_price"), "value.underlying_price") <= 0:
        raise OptionImportError("value.underlying_price must be positive")
    if not isinstance(value.get("currency"), str) or not value["currency"].strip():
        raise OptionImportError("value.currency must be a non-empty string")
    expiries = value.get("expiries")
    if not isinstance(expiries, list) or not expiries:
        raise OptionImportError("value.expiries must be a non-empty list")

    parsed: list[date] = []
    for index, expiry in enumerate(expiries):
        where = f"value.expiries[{index}]"
        if not isinstance(expiry, dict):
            raise OptionImportError(f"{where} must be an object")
        expiry_text = expiry.get("expiry")
        if not isinstance(expiry_text, str):
            raise OptionImportError(f"{where}.expiry must be an ISO date")
        try:
            parsed.append(date.fromisoformat(expiry_text))
        except ValueError as exc:
            raise OptionImportError(f"{where}.expiry must be an ISO date") from exc
        contracts = expiry.get("contracts")
        if not isinstance(contracts, list) or not contracts:
            raise OptionImportError(f"{where}.contracts must be a non-empty list")
        for position, contract in enumerate(contracts):
            cwhere = f"{where}.contracts[{position}]"
            if not isinstance(contract, dict):
                raise OptionImportError(f"{cwhere} must be an object")
            if contract.get("right") not in RIGHTS:
                raise OptionImportError(f"{cwhere}.right must be 'call' or 'put'")
            if _finite(contract.get("strike"), f"{cwhere}.strike") <= 0:
                raise OptionImportError(f"{cwhere}.strike must be positive")
            for field in ("bid", "ask", "open_interest"):
                _finite(contract.get(field), f"{cwhere}.{field}")
            if "implied_vol" in contract:
                vol = _finite(contract["implied_vol"], f"{cwhere}.implied_vol")
                if not 0.0 <= vol <= 3.0:
                    raise OptionImportError(
                        f"{cwhere}.implied_vol must be within [0, 3.0]"
                    )
    if parsed != sorted(parsed):
        raise OptionImportError("value.expiries must be sorted by expiry")
    if len(parsed) != len(set(parsed)):
        raise OptionImportError("value.expiries must contain unique dates")
    return value


def load_option_chain(source: Path, *, source_override: str | None = None) -> Observation:
    """Read and validate one fixture-shaped JSON snapshot, without writing."""

    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise OptionImportError(f"input cannot be read: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise OptionImportError(f"input is not valid UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise OptionImportError(f"input is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise OptionImportError("input must be a JSON object")
    if document.get("kind") != "option_chain":
        raise OptionImportError(f"kind must be 'option_chain', got {document.get('kind')!r}")
    try:
        entity_id = check_entity_id(document.get("entity_id"))
    except EntityIdError as exc:
        raise OptionImportError(f"entity_id: {exc}") from exc
    published_at = _timestamp(document.get("published_at"), "published_at")
    observed_at = _timestamp(document.get("observed_at"), "observed_at")
    expected_id = f"options:{entity_id}:{observed_at.isoformat()}"
    if document.get("id") != expected_id:
        raise OptionImportError(f"id must be {expected_id!r}, got {document.get('id')!r}")

    value = _validate_value(document.get("value"))
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    expected_hash = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if document.get("raw_hash") != expected_hash:
        raise OptionImportError(
            f"raw_hash must equal {expected_hash!r}, got {document.get('raw_hash')!r}"
        )
    source_name = source_override if source_override is not None else document.get("source")
    if not isinstance(source_name, str) or not source_name.strip():
        raise OptionImportError("source must be a non-empty string, or pass --source")
    return Observation(
        id=expected_id,
        entity_id=entity_id,
        kind=ObservationKind.option_chain,
        source=source_name,
        published_at=published_at,
        observed_at=observed_at,
        value=value,
        raw_hash=expected_hash,
    )
