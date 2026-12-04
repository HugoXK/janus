from __future__ import annotations

from datetime import datetime, timezone

import pytest

from janus.persona.profile import DIMENSIONS
from janus.persona.retrieval import (
    EvidenceDoc,
    EvidenceInputError,
    PersonaWeightsError,
    rank_evidence,
)
from janus.persona.weighting import build_persona

AS_OF = datetime(2026, 2, 24, tzinfo=timezone.utc)


def _profile(**overrides: float) -> dict[str, float]:
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile.update(overrides)
    return profile


def _corpus() -> list[EvidenceDoc]:
    return [
        EvidenceDoc(
            id="q-margins",
            text="gross margins expanded on price, not volume",
            categories=("quality",),
            published_at=datetime(2026, 2, 20, tzinfo=timezone.utc),
            source="filing",
        ),
        EvidenceDoc(
            id="m-rates",
            text="the curve re-steepened after the print",
            categories=("macro",),
            published_at=datetime(2026, 2, 21, tzinfo=timezone.utc),
            source="news",
        ),
        EvidenceDoc(
            id="c-breakout",
            text="breadth confirmed the breakout",
            categories=("contrarian", "quality"),
            published_at=datetime(2026, 2, 22, tzinfo=timezone.utc),
            source="news",
        ),
        EvidenceDoc(
            id="l-tape",
            text="the tape thinned into the close",
            categories=("liquidity",),
            published_at=datetime(2026, 2, 23, tzinfo=timezone.utc),
            source="news",
        ),
    ]


def _buffett() -> object:
    return build_persona(
        profile=_profile(quality=0.9, valuation=0.3, macro=0.2, contrarian=0.25),
        name="Buffett",
        persona_id="p-buffett",
    )


def _soros() -> object:
    return build_persona(
        profile=_profile(macro=0.9, contrarian=0.8, quality=0.4),
        name="Soros",
        persona_id="p-soros",
    )


def test_two_personas_rank_the_same_corpus_differently() -> None:
    buffett = rank_evidence(_corpus(), _buffett(), as_of=AS_OF, limit=3)
    soros = rank_evidence(_corpus(), _soros(), as_of=AS_OF, limit=3)

    assert buffett.evidence_ids != soros.evidence_ids
    assert buffett.evidence_ids[0] == "q-margins"
    assert soros.evidence_ids[0] == "m-rates"
    assert len(buffett.evidence_ids) == 3
    assert len(set(buffett.evidence_ids) | set(soros.evidence_ids)) == 4


def test_the_record_carries_the_persona_the_weights_and_the_ranking() -> None:
    ranked = rank_evidence(_corpus(), _buffett(), as_of=AS_OF, limit=2)
    record = ranked.to_record()

    assert record["retrieval"] == "persona-weights-v1"
    assert record["persona_id"] == "p-buffett"
    assert record["persona_name"] == "Buffett"
    assert record["as_of"] == "2026-02-24T00:00:00+00:00"
    assert record["weights"]["quality"] > record["weights"]["macro"]
    assert record["evidence_ids"] == list(ranked.evidence_ids)
    assert [pair[0] for pair in record["scores"]] == list(ranked.evidence_ids)
    assert record["reason"] is None
    assert record["excluded_published_after"] == 0


def test_evidence_published_after_as_of_never_enters_the_corpus() -> None:
    late = EvidenceDoc(
        id="z-tomorrow",
        text="published after the clock",
        categories=("quality",),
        published_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
    )
    ranked = rank_evidence([late, *_corpus()], _buffett(), as_of=AS_OF, limit=10)

    assert "z-tomorrow" not in ranked.evidence_ids
    assert ranked.excluded_published_after == 1
    assert len(ranked.evidence_ids) == 4


def test_a_naive_timestamp_is_refused_with_its_field_name() -> None:
    naive_doc = EvidenceDoc(
        id="n-naive",
        text="no timezone",
        categories=("quality",),
        published_at=datetime(2026, 2, 20),
    )
    with pytest.raises(EvidenceInputError, match="published_at must be timezone-aware"):
        rank_evidence([naive_doc], _buffett(), as_of=AS_OF)

    with pytest.raises(EvidenceInputError, match="as_of must be timezone-aware"):
        rank_evidence(_corpus(), _buffett(), as_of=datetime(2026, 2, 24))


def test_ties_are_broken_by_evidence_id_so_shuffling_does_not_move_the_ranking() -> None:
    same = ("macro",)
    items = [
        EvidenceDoc(
            id=name,
            text=f"identical weight {name}",
            categories=same,
            published_at=datetime(2026, 2, 20, tzinfo=timezone.utc),
        )
        for name in ("b-second", "a-first", "c-third")
    ]

    forward = rank_evidence(items, _buffett(), as_of=AS_OF)
    backward = rank_evidence(list(reversed(items)), _buffett(), as_of=AS_OF)

    assert forward.evidence_ids == ("a-first", "b-second", "c-third")
    assert forward.evidence_ids == backward.evidence_ids


def test_an_empty_corpus_is_an_explicit_empty_ranking_not_an_error() -> None:
    ranked = rank_evidence([], _buffett(), as_of=AS_OF)

    assert ranked.evidence_ids == ()
    assert ranked.scores == ()
    assert ranked.reason == "no evidence at or before 2026-02-24T00:00:00+00:00"

    late = EvidenceDoc(
        id="later",
        text="after the clock",
        categories=("quality",),
        published_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
    )
    filtered = rank_evidence([late], _buffett(), as_of=AS_OF)
    assert filtered.evidence_ids == ()
    assert filtered.reason is not None and "1 item(s) published after it" in filtered.reason


def test_an_unusable_persona_is_a_typed_error_naming_it() -> None:
    empty_weights = build_persona(
        profile=_profile(), name="Empty", persona_id="p-empty"
    ).model_copy(update={"weights": {}})
    with pytest.raises(PersonaWeightsError, match=r"p-empty \(Empty\) has an empty weight"):
        rank_evidence(_corpus(), empty_weights, as_of=AS_OF)

    empty_profile = build_persona(
        profile=_profile(), name="Bare", persona_id="p-bare"
    ).model_copy(update={"profile": {}})
    with pytest.raises(PersonaWeightsError, match=r"p-bare \(Bare\) has an empty profile"):
        rank_evidence(_corpus(), empty_profile, as_of=AS_OF)

    negative = {
        "horizon": -0.5,
        "drawdown": -0.5,
        "concentration": -0.5,
        "valuation": -1.5,
        "macro": -1.5,
        "quality": -1.5,
        "contrarian": -1.5,
        "liquidity": -1.5,
        "discipline": -0.5,
    }
    zeroed = build_persona(profile=negative, name="Zero", persona_id="p-zero")
    with pytest.raises(PersonaWeightsError, match="every feature weight is zero or negative"):
        rank_evidence(_corpus(), zeroed, as_of=AS_OF)


def test_limit_must_be_positive() -> None:
    with pytest.raises(EvidenceInputError, match="limit must be a positive integer"):
        rank_evidence(_corpus(), _buffett(), as_of=AS_OF, limit=0)
