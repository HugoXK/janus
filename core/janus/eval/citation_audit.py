"""Claim-level citation audit for the four-section daily brief (#142).

The brief stamps every fact line with ``[source=<id> as_of=<stamp>]``. This
module treats each such line as one claim, resolves every source token against
the store, re-checks the as-of independently, attaches the existing conflict
groups, and reports a reproducible coverage/strength figure. It is a pure read:
no wall clock, no network, no randomness, no writes to the store, and no
change to the brief's own output.

It is an auditor, not a renderer, and not a correctness proof: the score says
how traceable a claim's citations are, not whether the claim is true. It is
research tooling, not investment advice.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from ..brief.render import INSUFFICIENT, render_market_brief
from ..memory.conflicts import ConflictGroup, scan_store
from ..memory.models import Observation, Thesis
from ..memory.spans import SpanStore
from ..memory.store import JanusStore

SPAN_STRENGTH = 3
OBSERVATION_STRENGTH = 2
THESIS_STRENGTH = 2
UNRESOLVED_STRENGTH = 0
BREADTH_SECTION = "breadth"


class CitationAuditError(ValueError):
    """The audit question itself is malformed (for example a naive as-of)."""


@dataclass(frozen=True)
class CitationRef:
    """One token from a claim's ``source``, resolved as far as the store allows."""

    token: str
    kind: str
    ref_id: Optional[str]
    strength: int
    published_at: Optional[str] = None
    lookahead: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "kind": self.kind,
            "id": self.ref_id,
            "strength": self.strength,
            "published_at": self.published_at,
            "lookahead": self.lookahead,
        }


@dataclass(frozen=True)
class CitationClaim:
    """One fact line, with the weakest-link strength across its refs."""

    section: str
    text_digest: str
    as_of_stamp: Optional[str]
    refs: tuple[CitationRef, ...]
    strength: int
    cited: bool
    conflict: bool
    conflict_keys: tuple[tuple[str, str], ...]
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "text_digest": self.text_digest,
            "as_of_stamp": self.as_of_stamp,
            "refs": [ref.to_dict() for ref in self.refs],
            "strength": self.strength,
            "cited": self.cited,
            "conflict": self.conflict,
            "conflict_keys": [list(key) for key in self.conflict_keys],
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class InsufficientLine:
    section: str
    text_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {"section": self.section, "text_digest": self.text_digest}


@dataclass(frozen=True)
class CitationAudit:
    """Deterministic result of auditing one rendered brief payload."""

    as_of: str
    benchmark: str
    watchlist: tuple[str, ...]
    claims: tuple[CitationClaim, ...]
    insufficient: tuple[InsufficientLine, ...]
    coverage: Optional[float]
    strength_score: Optional[float]
    status: str

    def _eligible(self) -> tuple[CitationClaim, ...]:
        return tuple(claim for claim in self.claims if "lookahead" not in claim.issues)

    @property
    def cited(self) -> int:
        return sum(1 for claim in self._eligible() if claim.cited)

    @property
    def span_backed(self) -> int:
        return sum(1 for claim in self._eligible() if claim.strength == SPAN_STRENGTH)

    @property
    def observation_only(self) -> int:
        return sum(1 for claim in self._eligible() if claim.strength == OBSERVATION_STRENGTH)

    @property
    def uncited(self) -> int:
        return sum(1 for claim in self._eligible() if claim.strength == UNRESOLVED_STRENGTH)

    @property
    def window_uncited(self) -> int:
        return sum(1 for claim in self._eligible() if "window_uncited" in claim.issues)

    @property
    def lookahead(self) -> int:
        return sum(1 for claim in self.claims if "lookahead" in claim.issues)

    @property
    def stale_stamp(self) -> int:
        return sum(1 for claim in self._eligible() if "stale_stamp" in claim.issues)

    @property
    def conflict(self) -> int:
        return sum(1 for claim in self._eligible() if claim.conflict)

    @property
    def unresolved(self) -> int:
        return sum(1 for claim in self._eligible() if "unresolved" in claim.issues)

    @staticmethod
    def _names(claims: Sequence[CitationClaim]) -> list[dict[str, str]]:
        return [
            {"section": claim.section, "text_digest": claim.text_digest} for claim in claims
        ]

    def to_dict(self) -> dict[str, Any]:
        eligible = self._eligible()
        body: dict[str, Any] = {
            "as_of": self.as_of,
            "benchmark": self.benchmark,
            "watchlist": list(self.watchlist),
            "claims": len(self.claims),
            "cited": self.cited,
            "span_backed": self.span_backed,
            "observation_only": self.observation_only,
            "uncited": self.uncited,
            "window_uncited": self.window_uncited,
            "lookahead": self.lookahead,
            "stale_stamp": self.stale_stamp,
            "conflict": self.conflict,
            "unresolved": self.unresolved,
            "status": self.status,
            "claim_details": [claim.to_dict() for claim in self.claims],
            "insufficient": [item.to_dict() for item in self.insufficient],
            "cited_claims": self._names([c for c in eligible if c.cited]),
            "span_backed_claims": self._names(
                [c for c in eligible if c.strength == SPAN_STRENGTH]
            ),
            "observation_only_claims": self._names(
                [c for c in eligible if c.strength == OBSERVATION_STRENGTH]
            ),
            "uncited_claims": self._names(
                [c for c in eligible if c.strength == UNRESOLVED_STRENGTH]
            ),
            "window_uncited_claims": self._names(
                [c for c in eligible if "window_uncited" in c.issues]
            ),
            "lookahead_claims": self._names(
                [c for c in self.claims if "lookahead" in c.issues]
            ),
            "stale_stamp_claims": self._names(
                [c for c in eligible if "stale_stamp" in c.issues]
            ),
            "conflict_claims": self._names([c for c in eligible if c.conflict]),
            "unresolved_claims": self._names(
                [c for c in eligible if "unresolved" in c.issues]
            ),
        }
        if self.coverage is not None:
            body["coverage"] = round(self.coverage, 6)
        if self.strength_score is not None:
            body["strength_score"] = round(self.strength_score, 6)
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        body["audit_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return body


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _resolve_observation(
    store: JanusStore, spans: SpanStore, token: str, as_of: datetime
) -> tuple[CitationRef, Optional[Observation]]:
    observation = store.get_observation(token)
    if observation is None:
        return (
            CitationRef(token=token, kind="unresolved", ref_id=token, strength=0),
            None,
        )
    kind = "span" if spans.list(token) else "observation"
    strength = SPAN_STRENGTH if kind == "span" else OBSERVATION_STRENGTH
    return (
        CitationRef(
            token=token,
            kind=kind,
            ref_id=observation.id,
            strength=strength,
            published_at=observation.published_at.isoformat(),
            lookahead=observation.published_at > as_of,
        ),
        observation,
    )


def _resolve_thesis(
    store: JanusStore, token: str, as_of: datetime
) -> tuple[CitationRef, Optional[Thesis]]:
    thesis_id = token[len("thesis:") :]
    thesis = store.get_thesis(thesis_id)
    if thesis is None:
        return (
            CitationRef(token=token, kind="unresolved", ref_id=thesis_id, strength=0),
            None,
        )
    return (
        CitationRef(
            token=token,
            kind="thesis",
            ref_id=thesis.id,
            strength=THESIS_STRENGTH,
            published_at=thesis.created_at.isoformat(),
            lookahead=thesis.created_at > as_of,
        ),
        thesis,
    )


def _resolve_token(
    store: JanusStore, spans: SpanStore, token: str, as_of: datetime
) -> tuple[CitationRef, Optional[Observation]]:
    if token.startswith("thesis:"):
        ref, _ = _resolve_thesis(store, token, as_of)
        return ref, None
    return _resolve_observation(store, spans, token, as_of)


def _conflict_keys(
    groups: Sequence[ConflictGroup], observation: Observation
) -> tuple[tuple[str, str], ...]:
    keys: set[tuple[str, str]] = set()
    for group in groups:
        if any(value.observation_id == observation.id for value in group.values):
            keys.add((group.kind, group.fact_key))
    return tuple(sorted(keys))


def _audit_claim(
    *,
    store: JanusStore,
    spans: SpanStore,
    section: str,
    text: str,
    source: str,
    stamp: Optional[str],
    payload_stamp: str,
    as_of: datetime,
    tiers: Optional[dict[str, float]],
    conflict_cache: dict[str, list[ConflictGroup]],
) -> CitationClaim:
    issues: set[str] = set()
    if stamp != payload_stamp:
        issues.add("stale_stamp")

    refs: list[CitationRef] = []
    conflict_keys: set[tuple[str, str]] = set()
    for token in dict.fromkeys(token.strip() for token in source.split(",")):
        ref, observation = _resolve_token(store, spans, token, as_of)
        refs.append(ref)
        if ref.kind == "unresolved":
            issues.add("unresolved")
        if ref.lookahead:
            issues.add("lookahead")
        if observation is None:
            continue
        groups = conflict_cache.get(observation.entity_id)
        if groups is None:
            groups = scan_store(store, observation.entity_id, as_of, tiers=tiers)
            conflict_cache[observation.entity_id] = groups
        conflict_keys.update(_conflict_keys(groups, observation))

    if not refs:
        issues.add("no_refs")
    raw_strength = min((ref.strength for ref in refs), default=UNRESOLVED_STRENGTH)
    strength = raw_strength
    if section == BREADTH_SECTION:
        # Breadth's moving average reads 200 closes per entity while the source
        # cites only the latest one: traceable, but the window itself is uncited.
        strength = min(raw_strength, OBSERVATION_STRENGTH)
        issues.add("window_uncited")

    return CitationClaim(
        section=section,
        text_digest=_digest(text),
        as_of_stamp=stamp,
        refs=tuple(refs),
        strength=strength,
        cited=strength >= 1,
        conflict=bool(conflict_keys),
        conflict_keys=tuple(sorted(conflict_keys)),
        issues=tuple(sorted(issues)),
    )


def audit_brief(
    store: JanusStore,
    as_of: datetime,
    *,
    watchlist: Sequence[str] = (),
    benchmark: str = "SPY",
    tiers: Optional[dict[str, float]] = None,
) -> CitationAudit:
    """Audit every fact line in the four-section brief rendered at ``as_of``.

    ``as_of`` must carry a timezone. The payload is rendered by the existing
    brief renderer; this function only reads it and independently re-checks the
    store. Same store and same arguments produce the same ``to_dict()`` bytes.
    """

    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise CitationAuditError("as_of must be timezone-aware")
    stamp = as_of.astimezone(timezone.utc)
    entities = tuple(str(entity) for entity in watchlist)
    payload = render_market_brief(store, stamp, watchlist=entities, benchmark=benchmark)

    spans = SpanStore(store)
    claims: list[CitationClaim] = []
    insufficient: list[InsufficientLine] = []
    conflict_cache: dict[str, list[ConflictGroup]] = {}
    for section in payload["sections"]:
        for line in section["lines"]:
            text = str(line.get("text", ""))
            source = line.get("source")
            if source is None or text.startswith(INSUFFICIENT):
                insufficient.append(
                    InsufficientLine(section=section["name"], text_digest=_digest(text))
                )
                continue
            claims.append(
                _audit_claim(
                    store=store,
                    spans=spans,
                    section=section["name"],
                    text=text,
                    source=str(source),
                    stamp=line.get("as_of"),
                    payload_stamp=payload["as_of"],
                    as_of=stamp,
                    tiers=tiers,
                    conflict_cache=conflict_cache,
                )
            )

    eligible = [claim for claim in claims if "lookahead" not in claim.issues]
    denominator = len(eligible)
    if denominator:
        cited = sum(1 for claim in eligible if claim.cited)
        total = sum(claim.strength for claim in eligible)
        coverage: Optional[float] = round(cited / denominator, 6)
        strength_score: Optional[float] = round(total / (3 * denominator), 6)
        status = "ok"
    else:
        coverage = None
        strength_score = None
        status = "no_claims"

    return CitationAudit(
        as_of=payload["as_of"],
        benchmark=benchmark,
        watchlist=entities,
        claims=tuple(claims),
        insufficient=tuple(insufficient),
        coverage=coverage,
        strength_score=strength_score,
        status=status,
    )
