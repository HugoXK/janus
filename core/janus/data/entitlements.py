"""Data-vendor entitlement windows and SLA record (#55 follow-up).

A licence posture answers *may Janus keep or move this source*. It does not say
*whether the contract is active right now*, *how many seats it covers*, or *what
support the vendor promised*. An operator can supply a small JSON contract
register; an outbound export is then refused unless every source is covered by
a contract active at the write's own timestamp.

The register is local and read-only: it performs no network lookup, stores no
credential, and never widens a legal posture. A contract can only make an
already-allowed export *more* restricted. Absence of a register leaves the
existing posture gate unchanged.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from ..config import Settings
from .licensing import LicenseConfigError

STATE_ACTIVE = "active"
STATE_EXPIRED = "expired"
STATE_NOT_YET = "not_yet"
STATE_UNCONTRACTED = "uncontracted"


class EntitlementError(LicenseConfigError):
    """The contract register is malformed or an overlap cannot be resolved."""


class EntitlementInactive(EntitlementError):
    """No contract covers a source at the requested timestamp."""

    def __init__(self, source: str, at: datetime) -> None:
        super().__init__(
            f"source {source!r} has no active entitlement at {at.isoformat()}",
            source=source,
        )
        self.at = at


def _aware(value: Any, *, field: str, source: str | None = None) -> datetime:
    if not isinstance(value, datetime):
        raise EntitlementError(
            f"entitlement {field} must be a datetime", source=source, value=value
        )
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise EntitlementError(
            f"entitlement {field} must be timezone-aware", source=source, value=value
        )
    return value.astimezone(timezone.utc)


def _positive_int(value: Any, *, field: str, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EntitlementError(
            f"entitlement {field} for {source!r} must be an integer >= 1",
            source=source,
            value=value,
        )
    return value


@dataclass(frozen=True)
class Contract:
    """One vendor agreement and the sources/seats it covers."""

    vendor: str
    sources: tuple[str, ...]
    valid_from: datetime
    valid_to: datetime
    seats: Optional[int] = None
    sla_hours: Optional[int] = None
    support: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.vendor, str) or not self.vendor.strip():
            raise EntitlementError("contract vendor must be a non-empty string")
        if isinstance(self.sources, (str, bytes)) or not isinstance(self.sources, Iterable):
            raise EntitlementError(
                f"contract {self.vendor!r} sources must be a list", source=self.vendor
            )
        cleaned = tuple(str(source).strip() for source in self.sources)
        if not cleaned or any(not source for source in cleaned):
            raise EntitlementError(
                f"contract {self.vendor!r} needs at least one non-empty source",
                source=self.vendor,
            )
        if len(set(cleaned)) != len(cleaned):
            raise EntitlementError(
                f"contract {self.vendor!r} repeats a source", source=self.vendor
            )
        object.__setattr__(self, "sources", cleaned)
        start = _aware(self.valid_from, field="valid_from", source=self.vendor)
        end = _aware(self.valid_to, field="valid_to", source=self.vendor)
        if end <= start:
            raise EntitlementError(
                f"contract {self.vendor!r} valid_to must be after valid_from",
                source=self.vendor,
            )
        object.__setattr__(self, "valid_from", start)
        object.__setattr__(self, "valid_to", end)
        if self.seats is not None:
            object.__setattr__(
                self, "seats", _positive_int(self.seats, field="seats", source=self.vendor)
            )
        if self.sla_hours is not None:
            object.__setattr__(
                self,
                "sla_hours",
                _positive_int(self.sla_hours, field="sla_hours", source=self.vendor),
            )
        for field in ("support", "notes"):
            if not isinstance(getattr(self, field), str):
                raise EntitlementError(
                    f"contract {self.vendor!r} {field} must be a string",
                    source=self.vendor,
                )

    def covers(self, source: str, at: datetime) -> bool:
        stamp = _aware(at, field="as_of")
        return (
            source in self.sources
            and self.valid_from <= stamp < self.valid_to
        )

    def state(self, source: str, at: datetime) -> str:
        stamp = _aware(at, field="as_of")
        if source not in self.sources:
            return STATE_UNCONTRACTED
        if self.valid_from <= stamp < self.valid_to:
            return STATE_ACTIVE
        return STATE_EXPIRED if stamp >= self.valid_to else STATE_NOT_YET

    def as_dict(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "sources": list(self.sources),
            "valid_from": self.valid_from.isoformat(),
            "valid_to": self.valid_to.isoformat(),
            "seats": self.seats,
            "sla_hours": self.sla_hours,
            "support": self.support,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class EntitlementBook:
    contracts: tuple[Contract, ...]
    digest: str = ""

    def __post_init__(self) -> None:
        if not self.contracts:
            raise EntitlementError("entitlement register has no contracts")
        by_source: dict[str, list[Contract]] = {}
        for contract in self.contracts:
            for source in contract.sources:
                by_source.setdefault(source, []).append(contract)
        for source, contracts in by_source.items():
            ordered = sorted(contracts, key=lambda item: item.valid_from)
            for previous, current in zip(ordered, ordered[1:]):
                if current.valid_from < previous.valid_to:
                    raise EntitlementError(
                        f"contracts for source {source!r} overlap: "
                        f"{previous.vendor!r} and {current.vendor!r}",
                        source=source,
                    )

    @classmethod
    def from_config(cls, raw: Mapping[str, Any], *, digest: str = "") -> "EntitlementBook":
        if not isinstance(raw, Mapping):
            raise EntitlementError("entitlement register must be a JSON object")
        entries = raw.get("contracts")
        if not isinstance(entries, list) or not entries:
            raise EntitlementError("entitlement register needs a non-empty 'contracts' list")
        parsed: list[Contract] = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise EntitlementError(f"contract {index} must be an object")
            missing = [
                field
                for field in ("vendor", "sources", "valid_from", "valid_to")
                if field not in entry
            ]
            if missing:
                raise EntitlementError(
                    f"contract {index} is missing " + ", ".join(missing)
                )
            raw_sources = entry["sources"]
            if isinstance(raw_sources, (str, bytes)) or not isinstance(
                raw_sources, Iterable
            ):
                raise EntitlementError(
                    f"contract {index} sources must be a list", value=raw_sources
                )
            parsed.append(
                Contract(
                    vendor=str(entry["vendor"]),
                    sources=tuple(str(source) for source in raw_sources),
                    valid_from=_parse_stamp(entry["valid_from"], field="valid_from"),
                    valid_to=_parse_stamp(entry["valid_to"], field="valid_to"),
                    seats=entry.get("seats"),
                    sla_hours=entry.get("sla_hours"),
                    support=str(entry.get("support", "")),
                    notes=str(entry.get("notes", "")),
                )
            )
        return cls(tuple(parsed), digest=digest)

    @classmethod
    def from_file(cls, path: str | Path) -> "EntitlementBook":
        target = Path(path)
        try:
            body = target.read_bytes()
        except OSError as exc:
            raise EntitlementError(f"cannot read entitlement register {target}: {exc}") from exc
        try:
            raw = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EntitlementError(
                f"entitlement register {target} is not valid JSON: {exc}"
            ) from exc
        return cls.from_config(raw, digest=hashlib.sha256(body).hexdigest())

    def contract_for(self, source: str, at: datetime) -> Optional[Contract]:
        key = source.split(":", 1)[0]
        for contract in self.contracts:
            if contract.covers(key, at):
                return contract
        return None

    def require(self, source: str, at: datetime) -> Contract:
        contract = self.contract_for(source, at)
        if contract is None:
            raise EntitlementInactive(source, _aware(at, field="as_of"))
        return contract

    def status(
        self,
        at: datetime,
        *,
        seats_by_source: Optional[Mapping[str, int]] = None,
    ) -> tuple[dict[str, Any], ...]:
        stamp = _aware(at, field="as_of")
        seats = dict(seats_by_source or {})
        for source, used in seats.items():
            if isinstance(used, bool) or not isinstance(used, int) or used < 0:
                raise EntitlementError(
                    f"seats for {source!r} must be an integer >= 0",
                    source=source,
                    value=used,
                )
        sources = sorted(
            {source for contract in self.contracts for source in contract.sources}
            | set(seats)
        )
        rows: list[dict[str, Any]] = []
        for source in sources:
            chosen: Optional[Contract]
            active = self.contract_for(source, stamp)
            if active is not None:
                state = STATE_ACTIVE
                chosen = active
            else:
                candidates = [
                    contract for contract in self.contracts if source in contract.sources
                ]
                expired = [contract for contract in candidates if contract.valid_to <= stamp]
                upcoming = [contract for contract in candidates if contract.valid_from > stamp]
                chosen = max(expired, key=lambda item: item.valid_to, default=None)
                if chosen is None:
                    chosen = min(upcoming, key=lambda item: item.valid_from, default=None)
                if chosen is None:
                    state = STATE_UNCONTRACTED
                elif chosen.valid_to <= stamp:
                    state = STATE_EXPIRED
                else:
                    state = STATE_NOT_YET
            seats_used: Optional[int] = seats.get(source)
            seat_ok: Optional[bool] = None
            if chosen is not None and chosen.seats is not None and seats_used is not None:
                seat_ok = seats_used <= chosen.seats
            rows.append(
                {
                    "source": source,
                    "vendor": chosen.vendor if chosen else "",
                    "state": state,
                    "valid_from": chosen.valid_from.isoformat() if chosen else None,
                    "valid_to": chosen.valid_to.isoformat() if chosen else None,
                    "seats": chosen.seats if chosen else None,
                    "seats_used": seats_used,
                    "seat_ok": seat_ok,
                    "sla_hours": chosen.sla_hours if chosen else None,
                    "support": chosen.support if chosen else "",
                }
            )
        return tuple(rows)

    def as_dict(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "contracts": [contract.as_dict() for contract in self.contracts],
        }


def _parse_stamp(value: Any, *, field: str, source: str | None = None) -> datetime:
    if isinstance(value, datetime):
        return _aware(value, field=field, source=source)
    if not isinstance(value, str) or not value:
        raise EntitlementError(
            f"entitlement {field} must be an ISO-8601 timestamp",
            source=source,
            value=value,
        )
    try:
        return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")), field=field, source=source)
    except ValueError as exc:
        raise EntitlementError(
            f"entitlement {field} is not an ISO-8601 timestamp",
            source=source,
            value=value,
        ) from exc


def load_entitlements(settings: Settings | None = None) -> Optional[EntitlementBook]:
    """Load ``data.entitlements`` (path or inline object), or ``None``.

    ``None`` is the default and leaves the posture gate exactly as it was: an
    operator opts into entitlement enforcement by naming a register.
    """

    resolved = settings if settings is not None else Settings()
    raw = resolved.data.get("entitlements")
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        return EntitlementBook.from_config(raw)
    if isinstance(raw, str) and raw:
        return EntitlementBook.from_file(raw)
    raise EntitlementError(
        "data.entitlements must be a path or an inline contracts object",
        value=raw,
    )
