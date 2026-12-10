"""Per-source licence postures and the gates that enforce them.

The licence boundary for Janus is the store boundary.  A source whose terms
forbid keeping its data locally is refused *before* a fetch, so no observation
row, cache entry or partial payload exists to be exported later.  A source that
may be stored but not redistributed is still ingested; the outbound paths
(``retention export``, ``share request`` and ``archive export``) consult the
same posture before they write anything.

Every refusal is an event in the existing hash-chained ``audit_entry`` log.  The
table below is a reading of each vendor's terms at authoring time; it is not a
substitute for legal review.  Operators may narrow a posture in
``[data.sources.<source>]`` but may not declare a source the tree does not ship.
An adapter with no row fails closed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Iterable, Literal, Mapping
from uuid import uuid4

from ..config import Settings, load_settings
from ..memory.audit import AuditChain
from ..memory.models import utcnow

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..memory.audit import AuditEntry
    from ..memory.store import JanusStore


AUDIT_KIND_REFUSAL = "license_refusal"
AUDIT_KIND_EXPORT_DENIED = "license_export_denied"
LICENSE_AUDIT_KINDS = (AUDIT_KIND_REFUSAL, AUDIT_KIND_EXPORT_DENIED)

REFUSAL_UNKNOWN = "license_posture_unknown"
REFUSAL_STORAGE_DENIED = "license_storage_denied"
DENIED_CODE = "license_export_denied"
REASON_DENIED_SOURCE = "denied_source"
REASON_UNKNOWN_PROVENANCE = "unknown_provenance"
REASON_ENTITLEMENT_INACTIVE = "entitlement_inactive"

POSTURE_FIELDS = ("attribution", "export", "retention_days", "share", "storage")
DECISION_FIELDS = ("storage", "export", "share")


class LicenseDecision(str, Enum):
    """The closed set of decisions a posture can carry."""

    ALLOWED = "allowed"
    DENIED = "denied"


DECISION_VALUES = tuple(decision.value for decision in LicenseDecision)
DECISION_ALLOWED = "allowed|denied"


class LicenseConfigError(ValueError):
    """An operator declared a posture Janus cannot understand."""

    def __init__(
        self,
        message: str,
        *,
        source: str | None = None,
        value: object = None,
        allowed: str | None = None,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.value = value
        self.allowed = allowed


class LicenseExportDenied(RuntimeError):
    """An outbound path tried to move data its source forbids moving."""

    code = DENIED_CODE

    def __init__(
        self,
        source: str,
        *,
        capability: Literal["export", "share"],
        path: str,
        sources: Iterable[str] = (),
        reason: str = REASON_DENIED_SOURCE,
    ) -> None:
        self.source = source
        self.capability = capability
        self.path = path
        self.sources = tuple(sorted(set(sources) | {source})) if source else tuple(sorted(sources))
        self.reason = reason
        if reason == REASON_UNKNOWN_PROVENANCE:
            action = "export" if capability == "export" else "share"
            message = (
                f"{REASON_UNKNOWN_PROVENANCE}: no source is attached to {path!r}; "
                f"refusing to {action} data Janus cannot attribute"
            )
        elif reason == REASON_ENTITLEMENT_INACTIVE:
            action = "export" if capability == "export" else "share"
            message = (
                f"{REASON_ENTITLEMENT_INACTIVE}: sources {', '.join(self.sources)} "
                f"have no active entitlement; refusing to {action} through {path!r}"
            )
        else:
            verb = "exported" if capability == "export" else "shared"
            message = (
                f"source {source!r} may not be {verb} through {path!r}; "
                f"denied sources: {', '.join(self.sources)}"
            )
        super().__init__(message)


def _config_error(
    source: str,
    *,
    detail: str,
    value: object = None,
    allowed: str,
) -> LicenseConfigError:
    return LicenseConfigError(
        f"invalid license posture for source {source!r}: {detail}; allowed: {allowed}",
        source=source,
        value=value,
        allowed=allowed,
    )


@dataclass(frozen=True)
class LicensePosture:
    """What one source's terms permit Janus to do with its data."""

    source: str
    storage: LicenseDecision
    export: LicenseDecision
    share: LicenseDecision
    retention_days: int | None = None
    attribution: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("license posture source must be a non-empty string")
        for name in DECISION_FIELDS:
            object.__setattr__(
                self,
                name,
                _coerce_decision(self.source, name, getattr(self, name)),
            )
        if self.retention_days is not None:
            if isinstance(self.retention_days, bool) or not isinstance(
                self.retention_days, int
            ):
                raise ValueError(
                    f"invalid license posture for source {self.source!r}: "
                    f"retention_days={self.retention_days!r}; "
                    "allowed: non-negative integer or null"
                )
            if self.retention_days < 0:
                raise ValueError(
                    f"invalid license posture for source {self.source!r}: "
                    f"retention_days={self.retention_days!r}; "
                    "allowed: non-negative integer or null"
                )
        if not isinstance(self.attribution, str):
            raise ValueError(
                f"invalid license posture for source {self.source!r}: "
                f"attribution={self.attribution!r}; allowed: string"
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "storage": self.storage.value,
            "export": self.export.value,
            "share": self.share.value,
            "retention_days": self.retention_days,
            "attribution": self.attribution,
        }


def _coerce_decision(source: str, field: str, value: object) -> LicenseDecision:
    if isinstance(value, LicenseDecision):
        return value
    if isinstance(value, str) and value in DECISION_VALUES:
        return LicenseDecision(value)
    raise _config_error(
        source,
        detail=f"{field}={value!r}",
        value=value,
        allowed=DECISION_ALLOWED,
    )


# Sorted so that ``janus license list`` has one stable order without the caller
# having to remember to sort a dict.
BUILTIN_POSTURES: dict[str, LicensePosture] = {
    "fred": LicensePosture(
        source="fred",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.ALLOWED,
        share=LicenseDecision.ALLOWED,
        attribution="Federal Reserve Bank of St. Louis (FRED)",
    ),
    "gdelt": LicensePosture(
        source="gdelt",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.ALLOWED,
        share=LicenseDecision.ALLOWED,
        attribution="GDELT Project",
    ),
    "rss": LicensePosture(
        source="rss",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.ALLOWED,
        share=LicenseDecision.DENIED,
        attribution="Publisher of each feed item",
    ),
    "sec_edgar": LicensePosture(
        source="sec_edgar",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.ALLOWED,
        share=LicenseDecision.ALLOWED,
        attribution="U.S. Securities and Exchange Commission (EDGAR)",
    ),
    "tiingo": LicensePosture(
        source="tiingo",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.DENIED,
        share=LicenseDecision.DENIED,
        attribution="Tiingo",
    ),
    "yfinance": LicensePosture(
        source="yfinance",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.DENIED,
        share=LicenseDecision.DENIED,
        attribution="Yahoo Finance (via yfinance)",
    ),
    "akshare": LicensePosture(
        source="akshare",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.DENIED,
        share=LicenseDecision.DENIED,
        attribution="AkShare (aggregated exchange data)",
    ),
    "tushare": LicensePosture(
        source="tushare",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.DENIED,
        share=LicenseDecision.DENIED,
        attribution="Tushare Pro",
    ),
    "baostock": LicensePosture(
        source="baostock",
        storage=LicenseDecision.ALLOWED,
        export=LicenseDecision.DENIED,
        share=LicenseDecision.DENIED,
        attribution="BaoStock",
    ),
}

# The adapters the tree ships.  Kept explicit rather than derived from
# ``BUILTIN_POSTURES`` so that a deleted row is visible to ``janus license
# check`` as a missing posture instead of silently shrinking the check.
SHIPPED_SOURCES: tuple[str, ...] = (
    "akshare",
    "baostock",
    "fred",
    "gdelt",
    "rss",
    "sec_edgar",
    "tiingo",
    "tushare",
    "yfinance",
)


def _config_sources(settings: Settings) -> Mapping[str, Any]:
    raw = settings.data.get("sources", {})
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise LicenseConfigError(
            "invalid license posture configuration: data.sources must be a table",
            allowed="a table of source -> posture",
        )
    return raw


def load_postures(settings: Settings | None = None) -> dict[str, LicensePosture]:
    """Return built-in postures with operator overrides applied.

    Unknown override sources and unknown fields are rejected rather than
    ignored: a typo in a security-relevant table must not look like success.
    """

    resolved = settings if settings is not None else load_settings()
    table = dict(BUILTIN_POSTURES)
    raw_sources = _config_sources(resolved)
    for source in sorted(raw_sources):
        table[source] = _override_posture(source, raw_sources[source])
    return table


def _override_posture(source: str, raw: object) -> LicensePosture:
    if not isinstance(raw, dict):
        raise _config_error(
            source,
            detail=f"posture={raw!r}",
            value=raw,
            allowed="a table of posture fields",
        )
    base = BUILTIN_POSTURES.get(source)
    if base is None:
        raise LicenseConfigError(
            f"invalid license posture for source {source!r}: unknown source; "
            f"allowed sources: {'|'.join(SHIPPED_SOURCES)}; "
            f"values: {DECISION_ALLOWED}",
            source=source,
            value=raw,
            allowed="|".join(SHIPPED_SOURCES),
        )
    for field in sorted(raw):
        if field not in POSTURE_FIELDS:
            raise _config_error(
                source,
                detail=f"field {field!r}",
                value=field,
                allowed="|".join(POSTURE_FIELDS),
            )

    values: dict[str, Any] = {}
    for name in DECISION_FIELDS:
        if name not in raw:
            continue
        attempted = _coerce_decision(source, name, raw[name])
        base_value = getattr(base, name)
        if base_value is LicenseDecision.DENIED and attempted is LicenseDecision.ALLOWED:
            raise LicenseConfigError(
                f"invalid license posture for source {source!r}: cannot widen "
                f"{name} from {base_value.value!r} to {attempted.value!r}; "
                "widening needs a code change to BUILTIN_POSTURES",
                source=source,
                value=attempted.value,
                allowed=DECISION_ALLOWED,
            )
        values[name] = attempted
    if "retention_days" in raw:
        days = raw["retention_days"]
        if days is not None and (
            isinstance(days, bool) or not isinstance(days, int) or days < 0
        ):
            raise _config_error(
                source,
                detail=f"retention_days={days!r}",
                value=days,
                allowed="non-negative integer or null",
            )
        values["retention_days"] = days
    if "attribution" in raw:
        attribution = raw["attribution"]
        if not isinstance(attribution, str):
            raise _config_error(
                source,
                detail=f"attribution={attribution!r}",
                value=attribution,
                allowed="string",
            )
        values["attribution"] = attribution

    try:
        return replace(base, **values)
    except ValueError as exc:
        raise LicenseConfigError(str(exc), source=source) from exc


def resolve_posture(
    source: str,
    settings: Settings | None = None,
) -> LicensePosture | None:
    """Resolve one source name, including ``adapter:variant`` observation ids.

    ``None`` means the source has no declared posture.  Callers on the ingest
    path must refuse, never assume a default.
    """

    table = load_postures(settings)
    posture = table.get(source)
    if posture is not None:
        return posture
    return table.get(source.split(":", 1)[0])


def posture_policy(settings: Settings | None = None) -> Any:
    """Build a retention policy from the ``retention_days`` posture fields.

    Imported lazily so the data package and the memory package do not import
    each other at module load time.
    """

    from ..memory.retention import RetentionPolicy, RetentionRule

    rules = tuple(
        RetentionRule(source=source, max_age_days=posture.retention_days)
        for source, posture in sorted(load_postures(settings).items())
        if posture.retention_days is not None
    )
    return RetentionPolicy(rules=rules)


@dataclass(frozen=True)
class LicenseRefusal:
    """The typed result of an ingest attempt the posture gate stopped."""

    source: str
    code: str
    run_id: str
    posture: LicensePosture | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "code": self.code,
            "run_id": self.run_id,
            "posture": self.posture.as_dict() if self.posture is not None else None,
        }


def refusal_for(
    source: str,
    *,
    run_id: str,
    settings: Settings | None = None,
) -> LicenseRefusal | None:
    """Return a refusal when ``source`` may not be fetched at all."""

    posture = resolve_posture(source, settings)
    if posture is None:
        return LicenseRefusal(source=source, code=REFUSAL_UNKNOWN, run_id=run_id)
    if posture.storage is not LicenseDecision.ALLOWED:
        return LicenseRefusal(
            source=source,
            code=REFUSAL_STORAGE_DENIED,
            run_id=run_id,
            posture=posture,
        )
    return None


def record_refusal(
    chain: AuditChain,
    refusal: LicenseRefusal,
    *,
    recorded_at: datetime | None = None,
) -> AuditEntry:
    """Append the one audit row an ingest refusal is allowed to write."""

    return chain.append(
        AUDIT_KIND_REFUSAL,
        refusal.source,
        {
            "source": refusal.source,
            "code": refusal.code,
            "run_id": refusal.run_id,
            "posture": refusal.posture.as_dict() if refusal.posture is not None else None,
        },
        recorded_at=recorded_at or utcnow(),
    )


def sources_for_as_of(store: JanusStore, as_of: datetime) -> tuple[str, ...]:
    """Distinct observation sources the store holds at ``as_of``.

    This deliberately delegates to the archive helper so the share gate and
    the archive gate cannot drift apart on the point-in-time window rule.
    """

    from ..memory.snapshot_archive import snapshot_sources

    return snapshot_sources(store, as_of)


def sources_in_payload(payload: object) -> tuple[str, ...]:
    """Collect ``source`` / ``sources`` values from a share payload, recursively.

    Share payloads are free-form, so the gate has to find provenance wherever
    the caller put it.  Results are sorted to keep audit payloads stable.
    """

    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "source" and isinstance(value, str):
                    found.add(value)
                elif key == "sources":
                    if isinstance(value, str):
                        found.add(value)
                    elif isinstance(value, (list, tuple)):
                        for item in value:
                            if isinstance(item, str):
                                found.add(item)
                            else:
                                walk(item)
                    else:
                        walk(value)
                else:
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(payload)
    return tuple(sorted(found))


def guard_outbound(
    *,
    chain: AuditChain,
    sources: Iterable[str],
    capability: Literal["export", "share"],
    path: str,
    recorded_at: datetime | None = None,
    settings: Settings | None = None,
    require_provenance: bool = False,
) -> None:
    """Refuse an outbound write when any source forbids that capability.

    One audit row is appended per attempt, carrying the path, the capability
    and every denied source.  The attempt nonce keeps retries from colliding
    with the audit chain's duplicate-event guard.  With ``require_provenance``
    an empty source set is itself a refusal, not a pass.
    """

    if capability not in ("export", "share"):
        raise ValueError(f"unknown license capability: {capability}")
    declared = tuple(sorted({str(item) for item in sources}))
    if not declared and require_provenance:
        payload = {
            "capability": capability,
            "path": path,
            "sources": [],
            "unknown": [],
            "reason": REASON_UNKNOWN_PROVENANCE,
            "attempt": uuid4().hex,
        }
        chain.append(
            AUDIT_KIND_EXPORT_DENIED,
            "unknown",
            payload,
            recorded_at=recorded_at or utcnow(),
        )
        raise LicenseExportDenied(
            "",
            capability=capability,
            path=path,
            sources=(),
            reason=REASON_UNKNOWN_PROVENANCE,
        )

    table = load_postures(settings)
    denied: list[str] = []
    unknown: list[str] = []
    for source in declared:
        posture = table.get(source)
        if posture is None:
            posture = table.get(source.split(":", 1)[0])
        if posture is None:
            unknown.append(source)
            denied.append(source)
        elif getattr(posture, capability) is not LicenseDecision.ALLOWED:
            denied.append(source)
    if not denied:
        from .entitlements import load_entitlements

        book = load_entitlements(settings)
        if book is not None:
            stamp = recorded_at or utcnow()
            inactive = tuple(
                sorted({source for source in declared if book.contract_for(source, stamp) is None})
            )
            if inactive:
                payload = {
                    "capability": capability,
                    "path": path,
                    "sources": list(inactive),
                    "unknown": [],
                    "reason": REASON_ENTITLEMENT_INACTIVE,
                    "as_of": stamp.isoformat(),
                    "attempt": uuid4().hex,
                }
                chain.append(
                    AUDIT_KIND_EXPORT_DENIED,
                    inactive[0],
                    payload,
                    recorded_at=stamp,
                )
                raise LicenseExportDenied(
                    inactive[0],
                    capability=capability,
                    path=path,
                    sources=inactive,
                    reason=REASON_ENTITLEMENT_INACTIVE,
                )
        return

    ordered = tuple(sorted(set(denied)))
    payload = {
        "capability": capability,
        "path": path,
        "sources": list(ordered),
        "unknown": sorted(set(unknown)),
        "reason": REASON_DENIED_SOURCE,
        "attempt": uuid4().hex,
    }
    chain.append(
        AUDIT_KIND_EXPORT_DENIED,
        ordered[0],
        payload,
        recorded_at=recorded_at or utcnow(),
    )
    raise LicenseExportDenied(
        ordered[0],
        capability=capability,
        path=path,
        sources=ordered,
        reason=REASON_DENIED_SOURCE,
    )


def format_posture(posture: LicensePosture) -> str:
    """One deterministic line per posture for the human CLI."""

    retention = "none" if posture.retention_days is None else f"{posture.retention_days}d"
    return (
        f"{posture.source} storage={posture.storage.value} "
        f"export={posture.export.value} share={posture.share.value} "
        f"retention_days={retention} attribution={json.dumps(posture.attribution)}"
    )


def license_offenders(settings: Settings | None = None) -> tuple[str, ...]:
    """Return every reason ``janus license check`` should fail, sorted."""

    offenders: list[str] = []
    for source in SHIPPED_SOURCES:
        posture = BUILTIN_POSTURES.get(source)
        if posture is None:
            offenders.append(f"{source}: {REFUSAL_UNKNOWN}")
        elif not isinstance(posture, LicensePosture):
            offenders.append(f"{source}: invalid license posture")
        elif posture.source != source:
            offenders.append(f"{source}: posture names source {posture.source!r}")
    try:
        load_postures(settings)
    except LicenseConfigError as exc:
        offenders.append(str(exc))
    return tuple(sorted(offenders))
