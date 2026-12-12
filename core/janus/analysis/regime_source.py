"""Named, versioned regime labellers (#737).

The rule-based classifier is ``rule_based@1.0.0`` and the default; a learned
model must register here before a caller can ask for it, so promotion changes
a name, not a payload.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RegimeSource:
    """A regime labeller's stable name and version."""

    name: str
    version: str

    @property
    def qualified(self) -> str:
        """The ``name@version`` pair to write into a report."""

        return f"{self.name}@{self.version}"


RULE_BASED_SOURCE = RegimeSource("rule_based", "1.0.0")
DEFAULT_REGIME_SOURCE = RULE_BASED_SOURCE
REGIME_SOURCES: dict[str, RegimeSource] = {RULE_BASED_SOURCE.name: RULE_BASED_SOURCE}


class UnknownRegimeSource(ValueError):
    """A caller asked for a labeller that is not registered."""


def resolve_regime_source(source: str | None = None) -> RegimeSource:
    """Resolve an opt-in name; ``None`` (the default) is rule-based.

    Accepts ``rule_based`` or ``rule_based@1.0.0`` and refuses an unregistered
    name, so a typo cannot silently relabel a cohort.
    """

    if source is None:
        return DEFAULT_REGIME_SOURCE
    text = str(source).strip()
    name, _, version = text.partition("@")
    candidate = REGIME_SOURCES.get(name)
    if candidate is None or (version and version != candidate.version):
        known = ", ".join(sorted(item.qualified for item in REGIME_SOURCES.values()))
        raise UnknownRegimeSource(f"unknown regime source {text!r}; registered: {known}")
    return candidate


def pin_regime_provenance(source: str, version: str) -> tuple[str, str]:
    """Fill a missing version from the registry; keep caller strings otherwise.

    The ledger's regime labels are caller-supplied, so an unregistered source
    keeps exactly what the caller said rather than inventing a version.
    """

    text = str(source).strip() or "caller-supplied"
    pinned = str(version).strip() or "unversioned"
    if pinned != "unversioned":
        return text, pinned
    try:
        resolved = resolve_regime_source(text)
    except UnknownRegimeSource:
        return text, pinned
    return resolved.name, resolved.version
