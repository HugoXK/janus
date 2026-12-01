"""Point-in-time evidence graph: claims as nodes, supports/contradicts edges (#143).

A claim without a conflict view is a headline. This module keeps the supports
and the contradicts side by side, weights each edge, and states when a claim is
mixed. Edges are visible only if their source was published at or before
``as_of``; a missing or stale edge is reported, not smoothed into a score.

The module does not decide which side is right. It reports the evidence that was
available at the cut, with the source and timestamp that produced it. There is no
execution path.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

EVIDENCE_GRAPH_VERSION = "evidence-graph-v1"

POLARITIES = ("supports", "contradicts")
CLAIM_KINDS = ("thesis", "assumption", "catalyst", "risk", "falsifier", "claim")

DEFAULT_MIN_STRENGTH = 0.0


class EvidenceGraphError(ValueError):
    """Base class for evidence-graph failures."""


class InvalidClaim(EvidenceGraphError):
    """A claim id, text, or kind is malformed."""


class InvalidEvidenceEdge(EvidenceGraphError):
    """An edge id, polarity, strength, or timestamp is malformed."""


class UnknownClaim(EvidenceGraphError):
    """An edge points at a claim that is not in the graph."""


def _aware(value: Optional[datetime], label: str) -> datetime:
    if value is None or value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise InvalidEvidenceEdge(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class Claim:
    claim_id: str
    text: str
    kind: str = "claim"

    def __post_init__(self) -> None:
        if not isinstance(self.claim_id, str) or not self.claim_id:
            raise InvalidClaim("claim_id must be a non-empty string")
        if not isinstance(self.text, str) or not self.text.strip():
            raise InvalidClaim(f"claim {self.claim_id} text must be non-empty")
        if self.kind not in CLAIM_KINDS:
            raise InvalidClaim(
                f"claim {self.claim_id} kind must be one of {', '.join(CLAIM_KINDS)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {"claim_id": self.claim_id, "text": self.text, "kind": self.kind}


@dataclass(frozen=True)
class EvidenceEdge:
    edge_id: str
    claim_id: str
    observation_id: str
    polarity: str
    strength: float
    source: str
    published_at: datetime
    note: str = ""

    def __post_init__(self) -> None:
        for label, value in (
            ("edge_id", self.edge_id),
            ("claim_id", self.claim_id),
            ("observation_id", self.observation_id),
            ("source", self.source),
        ):
            if not isinstance(value, str) or not value:
                raise InvalidEvidenceEdge(f"{label} must be a non-empty string")
        if self.polarity not in POLARITIES:
            raise InvalidEvidenceEdge(
                f"edge {self.edge_id} polarity must be supports or contradicts"
            )
        number = float(self.strength)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise InvalidEvidenceEdge(
                f"edge {self.edge_id} strength must be in [0, 1]"
            )
        object.__setattr__(self, "strength", number)
        object.__setattr__(
            self,
            "published_at",
            _aware(self.published_at, f"edge {self.edge_id} published_at"),
        )
        if not isinstance(self.note, str):
            raise InvalidEvidenceEdge(f"edge {self.edge_id} note must be a string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "claim_id": self.claim_id,
            "observation_id": self.observation_id,
            "polarity": self.polarity,
            "strength": self.strength,
            "source": self.source,
            "published_at": self.published_at.isoformat(),
            "note": self.note,
        }


@dataclass(frozen=True)
class ClaimView:
    claim: Claim
    supports: tuple[EvidenceEdge, ...]
    contradicts: tuple[EvidenceEdge, ...]
    net_strength: float
    status: str

    @property
    def conflict(self) -> bool:
        return bool(self.supports and self.contradicts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim.to_dict(),
            "status": self.status,
            "conflict": self.conflict,
            "net_strength": round(self.net_strength, 12),
            "supports": [edge.to_dict() for edge in self.supports],
            "contradicts": [edge.to_dict() for edge in self.contradicts],
        }


@dataclass(frozen=True)
class EvidenceGraphReport:
    as_of: datetime
    claims: tuple[ClaimView, ...]
    edges: int
    excluded_after_as_of: int
    excluded_weak: int
    min_strength: float
    version: str = EVIDENCE_GRAPH_VERSION
    digest: str = ""

    @property
    def conflicts(self) -> tuple[str, ...]:
        return tuple(view.claim.claim_id for view in self.claims if view.conflict)

    @property
    def unresolved(self) -> tuple[str, ...]:
        return tuple(
            view.claim.claim_id for view in self.claims if view.status == "unresolved"
        )

    def claim(self, claim_id: str) -> ClaimView:
        for view in self.claims:
            if view.claim.claim_id == claim_id:
                return view
        raise UnknownClaim(f"claim not in graph: {claim_id}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "as_of": self.as_of.isoformat(),
            "min_strength": self.min_strength,
            "edges": self.edges,
            "excluded_after_as_of": self.excluded_after_as_of,
            "excluded_weak": self.excluded_weak,
            "conflicts": list(self.conflicts),
            "unresolved": list(self.unresolved),
            "digest": self.digest,
            "claims": [view.to_dict() for view in self.claims],
            "limitations": [
                "an edge strength is a stated prior, not an estimated effect",
                "the graph reports the evidence available at as_of; it does not "
                "decide which side is correct",
                "a supported claim is not a forecast and carries no execution path",
            ],
        }


def _status(supports: int, contradicts: int) -> str:
    if supports and contradicts:
        return "mixed"
    if supports:
        return "supported"
    if contradicts:
        return "contradicted"
    return "unresolved"


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def build_evidence_graph(
    claims: Iterable[Claim],
    edges: Iterable[EvidenceEdge],
    *,
    as_of: datetime,
    min_strength: float = DEFAULT_MIN_STRENGTH,
) -> EvidenceGraphReport:
    """Build the conflict view visible at ``as_of``.

    An edge published after the cut is excluded and counted. An edge weaker than
    ``min_strength`` is excluded and counted. An edge naming a claim that is not
    in the graph raises ``UnknownClaim``; it is a typing error, not a weak edge.
    """

    stamp = _aware(as_of, "as_of")
    floor = float(min_strength)
    if not math.isfinite(floor) or not 0.0 <= floor <= 1.0:
        raise EvidenceGraphError("min_strength must be in [0, 1]")

    by_id: dict[str, Claim] = {}
    for claim in claims:
        if claim.claim_id in by_id:
            raise InvalidClaim(f"duplicate claim id: {claim.claim_id}")
        by_id[claim.claim_id] = claim
    if not by_id:
        raise EvidenceGraphError("graph has no claims")

    visible: list[EvidenceEdge] = []
    excluded_after = 0
    excluded_weak = 0
    seen_edges: set[str] = set()
    for edge in edges:
        if edge.edge_id in seen_edges:
            raise InvalidEvidenceEdge(f"duplicate edge id: {edge.edge_id}")
        seen_edges.add(edge.edge_id)
        if edge.claim_id not in by_id:
            raise UnknownClaim(
                f"edge {edge.edge_id} names unknown claim {edge.claim_id}"
            )
        if edge.published_at > stamp:
            excluded_after += 1
            continue
        if edge.strength < floor:
            excluded_weak += 1
            continue
        visible.append(edge)
    visible.sort(key=lambda edge: (edge.published_at, edge.edge_id))

    views: list[ClaimView] = []
    for claim_id in sorted(by_id):
        claim = by_id[claim_id]
        supports = tuple(
            edge
            for edge in visible
            if edge.claim_id == claim_id and edge.polarity == "supports"
        )
        contradicts = tuple(
            edge
            for edge in visible
            if edge.claim_id == claim_id and edge.polarity == "contradicts"
        )
        net = sum(edge.strength for edge in supports) - sum(
            edge.strength for edge in contradicts
        )
        views.append(
            ClaimView(
                claim=claim,
                supports=supports,
                contradicts=contradicts,
                net_strength=net,
                status=_status(len(supports), len(contradicts)),
            )
        )

    content = {
        "version": EVIDENCE_GRAPH_VERSION,
        "as_of": stamp.isoformat(),
        "min_strength": floor,
        "claims": [view.claim.claim_id for view in views],
        "edges": [edge.to_dict() for edge in visible],
    }
    return EvidenceGraphReport(
        as_of=stamp,
        claims=tuple(views),
        edges=len(visible),
        excluded_after_as_of=excluded_after,
        excluded_weak=excluded_weak,
        min_strength=floor,
        digest=hashlib.sha256(_canonical(content)).hexdigest(),
    )


def claims_from_thesis(thesis: Any) -> list[Claim]:
    """Turn a stored thesis into a claim node plus one per clause.

    The clause ids are positional and stable for a given thesis: adding a new
    assumption appends a node and never renames an earlier one.
    """

    base = f"thesis:{thesis.id}"
    claims = [Claim(f"{base}:statement", str(thesis.statement), "thesis")]
    for field, kind in (
        ("assumptions", "assumption"),
        ("catalysts", "catalyst"),
        ("risks", "risk"),
        ("falsifiers", "falsifier"),
    ):
        for index, text in enumerate(getattr(thesis, field, None) or []):
            claims.append(Claim(f"{base}:{kind}:{index}", str(text), kind))
    return claims
