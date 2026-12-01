"""Evidence-graph tests (#143).

The graph is only useful if supports and contradicts stay separate. Every test
asserts both sides and the point-in-time cut rather than a single net number.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from janus.analysis.evidence_graph import (
    EVIDENCE_GRAPH_VERSION,
    Claim,
    EvidenceGraphError,
    EvidenceEdge,
    InvalidClaim,
    InvalidEvidenceEdge,
    UnknownClaim,
    build_evidence_graph,
    claims_from_thesis,
)
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)
PUBLISHED = AS_OF - timedelta(hours=2)


def _edge(
    identifier: str,
    claim_id: str,
    polarity: str,
    strength: float,
    *,
    published_at: datetime = PUBLISHED,
    source: str = "rss",
    observation_id: str = "obs-1",
) -> EvidenceEdge:
    return EvidenceEdge(
        edge_id=identifier,
        claim_id=claim_id,
        observation_id=observation_id,
        polarity=polarity,
        strength=strength,
        source=source,
        published_at=published_at,
    )


def _claims() -> list[Claim]:
    return [
        Claim("c1", "Growth accelerates", "thesis"),
        Claim("c2", "Margins hold", "assumption"),
        Claim("c3", "Guidance is raised", "catalyst"),
        Claim("c4", "No new competitor", "risk"),
    ]


def test_supports_and_contradicts_are_reported_side_by_side() -> None:
    edges = [
        _edge("e1", "c1", "supports", 0.8),
        _edge("e2", "c2", "contradicts", 0.4),
        _edge("e3", "c3", "supports", 0.7),
        _edge("e4", "c3", "contradicts", 0.5),
    ]
    report = build_evidence_graph(_claims(), edges, as_of=AS_OF)

    assert [view.claim.claim_id for view in report.claims] == ["c1", "c2", "c3", "c4"]
    assert report.claim("c1").status == "supported"
    assert report.claim("c1").net_strength == pytest.approx(0.8)
    assert report.claim("c2").status == "contradicted"
    assert report.claim("c2").net_strength == pytest.approx(-0.4)
    assert report.claim("c3").status == "mixed"
    assert report.claim("c3").conflict is True
    assert report.claim("c3").net_strength == pytest.approx(0.2)
    assert len(report.claim("c3").supports) == 1
    assert len(report.claim("c3").contradicts) == 1
    assert report.claim("c4").status == "unresolved"
    assert report.conflicts == ("c3",)
    assert report.unresolved == ("c4",)
    assert report.version == EVIDENCE_GRAPH_VERSION
    assert len(report.digest) == 64
    assert json.dumps(report.to_dict(), allow_nan=False)


def test_future_edges_are_excluded_and_counted() -> None:
    edges = [
        _edge("e1", "c1", "supports", 0.8, published_at=AS_OF + timedelta(seconds=1)),
    ]
    report = build_evidence_graph(_claims(), edges, as_of=AS_OF)

    assert report.edges == 0
    assert report.excluded_after_as_of == 1
    assert report.claim("c1").status == "unresolved"
    assert "future" not in json.dumps(report.to_dict())


def test_weak_edges_are_excluded_by_an_explicit_floor() -> None:
    edges = [
        _edge("e1", "c1", "supports", 0.2),
        _edge("e2", "c1", "supports", 0.8),
    ]
    report = build_evidence_graph(_claims(), edges, as_of=AS_OF, min_strength=0.5)

    assert report.edges == 1
    assert report.excluded_weak == 1
    assert report.claim("c1").net_strength == pytest.approx(0.8)


def test_unknown_and_duplicate_claims_fail_closed() -> None:
    with pytest.raises(UnknownClaim, match="unknown claim c9"):
        build_evidence_graph(
            _claims(), [_edge("e1", "c9", "supports", 0.5)], as_of=AS_OF
        )
    with pytest.raises(InvalidClaim, match="duplicate claim id"):
        build_evidence_graph(
            [Claim("c1", "one"), Claim("c1", "two")], [], as_of=AS_OF
        )
    with pytest.raises(EvidenceGraphError, match="no claims"):
        build_evidence_graph([], [], as_of=AS_OF)


def test_invalid_claim_and_edge_inputs_are_typed_errors() -> None:
    with pytest.raises(InvalidClaim, match="kind"):
        Claim("c1", "text", "rumour")
    with pytest.raises(InvalidClaim, match="claim_id"):
        Claim("", "text")
    with pytest.raises(InvalidClaim, match="text"):
        Claim("c1", "   ")
    with pytest.raises(InvalidEvidenceEdge, match="polarity"):
        _edge("e1", "c1", "maybe", 0.5)
    with pytest.raises(InvalidEvidenceEdge, match="strength"):
        _edge("e1", "c1", "supports", 1.5)
    with pytest.raises(InvalidEvidenceEdge, match="timezone-aware"):
        _edge(
            "e1",
            "c1",
            "supports",
            0.5,
            published_at=datetime(2026, 2, 1),
        )
    with pytest.raises(InvalidEvidenceEdge, match="source"):
        _edge("e1", "c1", "supports", 0.5, source="")


def test_edge_order_does_not_change_the_report() -> None:
    edges = [
        _edge("e1", "c1", "supports", 0.8),
        _edge("e2", "c1", "contradicts", 0.3),
        _edge("e3", "c3", "supports", 0.6),
    ]
    first = build_evidence_graph(_claims(), edges, as_of=AS_OF)
    second = build_evidence_graph(_claims(), list(reversed(edges)), as_of=AS_OF)

    assert first.to_dict() == second.to_dict()
    assert first.digest == second.digest


def test_claims_from_thesis_uses_stable_positional_ids() -> None:
    store = JanusStore(":memory:")
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME grows",
        horizon="1M",
        as_of=PUBLISHED,
        assumptions=["margins hold"],
        catalysts=["guidance raise"],
        risks=["new competitor"],
        falsifiers=["gross margin below 20%"],
    )

    claims = claims_from_thesis(thesis)

    assert [claim.claim_id for claim in claims] == [
        f"thesis:{thesis.id}:statement",
        f"thesis:{thesis.id}:assumption:0",
        f"thesis:{thesis.id}:catalyst:0",
        f"thesis:{thesis.id}:risk:0",
        f"thesis:{thesis.id}:falsifier:0",
    ]
    assert claims[0].kind == "thesis"
    assert claims[3].text == "new competitor"


def test_duplicate_edge_ids_fail_closed() -> None:
    edge = _edge("e1", "c1", "supports", 0.8)
    with pytest.raises(InvalidEvidenceEdge, match="duplicate edge id"):
        build_evidence_graph(claims=_claims(), edges=[edge, edge], as_of=AS_OF)


def test_a_stored_edge_still_resolves_after_the_thesis_is_reloaded(tmp_path) -> None:
    path = str(tmp_path / "janus.sqlite")
    store, thesis_id = _seed_store(path)
    claim_id = f"thesis:{thesis_id}:statement"
    edge = _edge("e1", claim_id, "supports", 0.8)

    first_claims = claims_from_thesis(ThesisTracker(store).list_active()[0])
    first = build_evidence_graph(claims=first_claims, edges=[edge], as_of=AS_OF)
    assert first.claim(claim_id).status == "supported"

    # A fresh store handle reads the same rows back, and the stored edge still
    # resolves because claims_from_thesis ids are positional, not generated.
    reloaded = claims_from_thesis(ThesisTracker(JanusStore(path)).list_active()[0])
    assert [claim.claim_id for claim in reloaded] == [
        claim.claim_id for claim in first_claims
    ]
    again = build_evidence_graph(claims=reloaded, edges=[edge], as_of=AS_OF)
    assert again.to_dict() == first.to_dict()
    assert again.digest == first.digest


def _seed_store(path: str = ":memory:") -> tuple[JanusStore, str]:
    store = JanusStore(path)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME grows",
        horizon="1M",
        as_of=PUBLISHED,
        assumptions=["margins hold"],
        risks=["new competitor"],
    )
    for identifier, published in (
        ("obs-1", PUBLISHED),
        ("obs-future", AS_OF + timedelta(days=1)),
    ):
        store.insert_observation(
            Observation(
                id=identifier,
                entity_id="ACME",
                kind=ObservationKind.news,
                source="rss",
                published_at=published,
                value={"title": identifier},
                raw_hash=f"hash-{identifier}",
            )
        )
    return store, thesis.id
