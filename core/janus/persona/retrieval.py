"""Persona-conditioned evidence retrieval (#46).

The persona does not write the prose. It weights the evidence before anything
writes prose, and the weights plus the ranked ids are part of the record, so a
review can show why this persona retrieved this evidence.

Three properties hold by construction:

* the read clock is the caller's ``as_of``: evidence published after it never
  enters the corpus, and nothing is dropped silently -- the count is reported;
* the ranking is the existing :meth:`PersonaPolicy.rank` (score, then evidence
  id), so shuffling the input cannot reorder it;
* an empty corpus is an explicit empty ranking with a reason, never an
  exception, while an unusable persona is a typed error naming the persona.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Optional

from ..analysis.feature_store import _normalize_as_of
from ..memory.models import Persona
from .weighting import EvidenceItem, PersonaPolicy

RETRIEVAL_VERSION = "persona-weights-v1"


class PersonaRetrievalError(ValueError):
    """Base class for retrieval refusals.

    It inherits ``ValueError`` so callers that already treat a bad argument as
    a ``ValueError`` fail closed, while the subclasses let a caller tell an
    input mistake from an unusable persona.
    """


class EvidenceInputError(PersonaRetrievalError):
    """An evidence item or a knob is malformed."""


class PersonaWeightsError(PersonaRetrievalError):
    """The persona carries no usable weights, so it cannot rank anything."""


@dataclass(frozen=True)
class EvidenceDoc:
    """One piece of news or filing evidence, with its publication time."""

    id: str
    text: str
    categories: tuple[str, ...]
    published_at: datetime
    source: str = ""


@dataclass(frozen=True)
class RankedEvidence:
    """The auditable outcome: who ranked what, at which clock, with what weights."""

    persona_id: str
    persona_name: str
    as_of: str
    weights: dict[str, float]
    evidence_ids: tuple[str, ...]
    scores: tuple[tuple[str, float], ...]
    excluded_published_after: int
    reason: Optional[str] = None

    def to_record(self) -> dict[str, Any]:
        """The review-record payload; JSON-ready and deterministic."""

        return {
            "retrieval": RETRIEVAL_VERSION,
            "persona_id": self.persona_id,
            "persona_name": self.persona_name,
            "as_of": self.as_of,
            "weights": dict(sorted(self.weights.items())),
            "evidence_ids": list(self.evidence_ids),
            "scores": [[item_id, score] for item_id, score in self.scores],
            "excluded_published_after": self.excluded_published_after,
            "reason": self.reason,
        }


def _stamp(value: datetime, label: str) -> str:
    try:
        return _normalize_as_of(value)
    except ValueError as exc:  # a naive stamp is ambiguous, never coerced
        raise EvidenceInputError(f"{label} must be timezone-aware") from exc


def _persona_weights(persona: Persona) -> dict[str, float]:
    """Resolve the weights the ranking will use, refusing an unusable persona."""

    if not persona.weights:
        raise PersonaWeightsError(
            f"persona {persona.id} ({persona.name}) has an empty weight vector"
        )
    if not persona.profile:
        raise PersonaWeightsError(
            f"persona {persona.id} ({persona.name}) has an empty profile"
        )
    weights = PersonaPolicy(persona.profile).feature_weights()
    if not weights or max(weights.values()) <= 0.0:
        raise PersonaWeightsError(
            f"persona {persona.id} ({persona.name}) has no usable weights: "
            "every feature weight is zero or negative"
        )
    return weights


def _validate(doc: EvidenceDoc) -> None:
    if not doc.id:
        raise EvidenceInputError("evidence id must be non-empty")
    if not doc.text:
        raise EvidenceInputError(f"evidence {doc.id}: text must be non-empty")


def rank_evidence(
    items: Iterable[EvidenceDoc],
    persona: Persona,
    *,
    as_of: datetime,
    limit: Optional[int] = None,
) -> RankedEvidence:
    """Rank ``items`` for ``persona`` at ``as_of``.

    Only evidence with ``published_at <= as_of`` enters the corpus; the number
    left out is reported as ``excluded_published_after`` rather than dropped
    silently. Ties are broken by evidence id, so the same corpus, persona and
    clock always produce the same ranking.
    """

    clock = _stamp(as_of, "as_of")
    if limit is not None and limit <= 0:
        raise EvidenceInputError("limit must be a positive integer")

    weights = _persona_weights(persona)

    eligible: list[EvidenceItem] = []
    excluded = 0
    seen: set[str] = set()
    for doc in items:
        _validate(doc)
        if doc.id in seen:
            raise EvidenceInputError(f"duplicate evidence id: {doc.id}")
        seen.add(doc.id)
        _stamp(doc.published_at, f"evidence {doc.id}: published_at")
        if doc.published_at > as_of:
            excluded += 1
            continue
        eligible.append(
            EvidenceItem(
                id=doc.id,
                text=doc.text,
                categories=tuple(doc.categories),
                source=doc.source,
            )
        )

    if not eligible:
        reason = f"no evidence at or before {clock}"
        if excluded:
            reason = f"{reason}: {excluded} item(s) published after it"
        return RankedEvidence(
            persona_id=persona.id,
            persona_name=persona.name,
            as_of=clock,
            weights=weights,
            evidence_ids=(),
            scores=(),
            excluded_published_after=excluded,
            reason=reason,
        )

    policy = PersonaPolicy(persona.profile)
    ranked = policy.rank(eligible)
    if limit is not None:
        ranked = ranked[:limit]
    scores = tuple((item.id, policy.score(item)) for item in ranked)
    return RankedEvidence(
        persona_id=persona.id,
        persona_name=persona.name,
        as_of=clock,
        weights=weights,
        evidence_ids=tuple(item.id for item in ranked),
        scores=scores,
        excluded_published_after=excluded,
    )
