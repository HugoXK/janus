from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.persona.evolution import EvolutionError, fitness, split_windows
from janus.persona.profile import DIMENSIONS
from janus.persona.tournament import TournamentScenario
from janus.persona.weighting import build_persona

AS_OF = datetime(2026, 1, 15, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "persona" / "evolution.json"


def _scenarios() -> list[TournamentScenario]:
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [TournamentScenario.from_dict(row) for row in payload["scenarios"]]


def _persona(persona_id: str = "p1"):
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile["rsi_14"] = 1.0
    return build_persona(profile=profile, name="Fixture", persona_id=persona_id)


def _digest(report: dict[str, object]) -> str:
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_split_windows_cuts_on_as_of() -> None:
    train, holdout = split_windows(_scenarios(), AS_OF, 1 / 3)
    assert (len(train), len(holdout)) == (4, 2)
    assert all(scenario.resolved_at <= AS_OF for scenario in train)
    assert all(scenario.resolved_at > AS_OF for scenario in holdout)


def test_split_windows_rejects_an_empty_holdout_naming_as_of() -> None:
    late = datetime(2026, 3, 1, tzinfo=timezone.utc)
    with pytest.raises(EvolutionError) as raised:
        split_windows(_scenarios(), late, 0.2)
    assert raised.value.code == "holdout_empty"
    assert late.isoformat() in str(raised.value)


@pytest.mark.parametrize("fraction", [0, 1, -0.1, 1.5])
def test_invalid_window_fraction_names_the_value(fraction: float) -> None:
    with pytest.raises(EvolutionError) as raised:
        split_windows(_scenarios(), AS_OF, fraction)
    assert raised.value.code == "window_invalid"
    assert str(fraction) in str(raised.value)


def test_split_windows_rejects_an_empty_scenario_set() -> None:
    with pytest.raises(EvolutionError) as raised:
        split_windows([], AS_OF, 0.2)
    assert raised.value.code == "window_invalid"
    assert "as_of" in str(raised.value)


def test_fitness_shape_and_cut() -> None:
    report = fitness(_scenarios(), _persona(), AS_OF)
    assert set(report) == {"persona_id", "n", "brier", "log_loss", "score"}
    assert report["persona_id"] == "p1"
    assert report["n"] == 4
    assert isinstance(report["brier"], float)
    assert isinstance(report["log_loss"], float)
    assert isinstance(report["score"], float)
    assert 0.0 <= report["score"] <= 1.0


def test_fitness_ignores_rows_resolved_after_the_cut() -> None:
    scenarios = _scenarios()
    before = _digest(fitness(scenarios, _persona(), AS_OF))
    late = TournamentScenario(
        id="ev-2026-02-10",
        entity_id="ACME",
        as_of=datetime(2026, 1, 20, tzinfo=timezone.utc),
        resolved_at=datetime(2026, 2, 10, tzinfo=timezone.utc),
        outcome=1.0,
        features={"rsi_14": 80.0, "return_21d": 0.09, "breadth": 0.9},
        realized_return=0.08,
    )
    after = _digest(fitness([*scenarios, late], _persona(), AS_OF))
    assert before == after


def test_fitness_is_deterministic() -> None:
    first = _digest(fitness(_scenarios(), _persona(), AS_OF))
    second = _digest(fitness(_scenarios(), _persona(), AS_OF))
    assert first == second


# ---------------------------------------------------------------------------
# Promotion gate (#572): a candidate is promoted only on held-out evidence and
# only on a strict improvement; the decision never writes to the store.
# ---------------------------------------------------------------------------
from janus.memory.models import Persona  # noqa: E402
from janus.memory.store import JanusStore  # noqa: E402
from janus.persona.evolution import Promotion, evaluate_promotion  # noqa: E402
from janus.persona.lineage import persona_digest  # noqa: E402

CUT = datetime(2026, 1, 10, tzinfo=timezone.utc)
PROMOTION_AS_OF = datetime(2026, 1, 31, tzinfo=timezone.utc)


def _holdout_rows() -> list[TournamentScenario]:
    """Two rows that resolve between the fitness cut and the promotion as_of."""

    return [
        TournamentScenario(
            id="ho-up",
            entity_id="ACME",
            as_of=datetime(2025, 12, 20, tzinfo=timezone.utc),
            resolved_at=datetime(2026, 1, 20, tzinfo=timezone.utc),
            outcome=1.0,
            features={"rsi_14": 90.0, "return_21d": 0.2, "breadth": 0.9},
            realized_return=0.1,
        ),
        TournamentScenario(
            id="ho-down",
            entity_id="ACME",
            as_of=datetime(2025, 12, 27, tzinfo=timezone.utc),
            resolved_at=datetime(2026, 1, 27, tzinfo=timezone.utc),
            outcome=0.0,
            features={"rsi_14": 10.0, "return_21d": -0.2, "breadth": 0.1},
            realized_return=-0.1,
        ),
    ]


def _profile(**overrides: float) -> dict[str, float]:
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile.update(overrides)
    return profile


def _store_with(incumbent: Persona) -> JanusStore:
    store = JanusStore(":memory:")
    store.insert_persona(incumbent)
    return store


def test_promotion_shape_and_candidate_digest() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(
        profile=_profile(contrarian=1.0), name="Candidate", persona_id="p2"
    )
    promotion = evaluate_promotion(
        incumbent,
        candidate,
        _holdout_rows(),
        7,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )
    assert isinstance(promotion, Promotion)
    payload = promotion.as_dict()
    assert set(
        {
            "winner",
            "incumbent_id",
            "candidate_id",
            "heldout_delta",
            "seed",
            "persona_digest",
            "decision",
        }
    ) <= set(payload)
    assert promotion.incumbent_id == "p1"
    assert promotion.candidate_id == "p2"
    assert promotion.seed == 7
    assert promotion.persona_digest == persona_digest(candidate)
    assert promotion.persona_digest == promotion.persona_digest.lower()
    int(promotion.persona_digest, 16)
    assert promotion.holdout_n == 2
    assert promotion.fitness_cut == CUT.isoformat()
    assert promotion.as_of == PROMOTION_AS_OF.isoformat()


def test_a_strictly_better_candidate_is_promoted() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(
        profile=_profile(contrarian=1.0), name="Candidate", persona_id="p2"
    )
    promotion = evaluate_promotion(
        incumbent,
        candidate,
        _holdout_rows(),
        11,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )
    assert promotion.decision == "promote"
    assert promotion.winner == "p2"
    assert promotion.heldout_delta > 0
    assert promotion.candidate_score > promotion.incumbent_score


def test_a_worse_candidate_gets_no_promotion_and_leaves_the_store_untouched() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(
        profile=_profile(contrarian=0.0), name="Candidate", persona_id="p2"
    )
    store = _store_with(incumbent)
    before_count = len(store.list_personas())
    before_digest = persona_digest(store.get_persona("p1"))
    promotion = evaluate_promotion(
        incumbent,
        candidate,
        _holdout_rows(),
        3,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )
    assert promotion.decision == "no_promotion"
    assert promotion.winner == "p1"
    assert promotion.heldout_delta < 0
    assert len(store.list_personas()) == before_count
    assert persona_digest(store.get_persona("p1")) == before_digest


def test_an_exact_tie_gets_no_promotion() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(profile=_profile(), name="Lookalike", persona_id="p2")
    promotion = evaluate_promotion(
        incumbent,
        candidate,
        _holdout_rows(),
        0,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )
    assert promotion.decision == "no_promotion"
    assert promotion.winner == "p1"
    assert promotion.heldout_delta == 0.0


def test_promotion_deterministic_over_the_same_fixture_seed_and_as_of() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(
        profile=_profile(contrarian=1.0), name="Candidate", persona_id="p2"
    )
    first = evaluate_promotion(
        incumbent, candidate, _holdout_rows(), 5, fitness_cut=CUT, as_of=PROMOTION_AS_OF
    )
    second = evaluate_promotion(
        incumbent, candidate, _holdout_rows(), 5, fitness_cut=CUT, as_of=PROMOTION_AS_OF
    )
    assert first.to_json() == second.to_json()
    assert _digest(first.as_dict()) == _digest(second.as_dict())


def test_empty_holdout_names_both_cuts() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(profile=_profile(), name="Candidate", persona_id="p2")
    train_only = [scenario for scenario in _holdout_rows() if scenario.resolved_at <= CUT]
    with pytest.raises(EvolutionError) as raised:
        evaluate_promotion(
            incumbent,
            candidate,
            train_only,
            1,
            fitness_cut=CUT,
            as_of=PROMOTION_AS_OF,
        )
    assert raised.value.code == "holdout_empty"
    assert CUT.isoformat() in str(raised.value)
    assert PROMOTION_AS_OF.isoformat() in str(raised.value)


def test_missing_incumbent_digest_names_the_input() -> None:
    candidate = build_persona(profile=_profile(), name="Candidate", persona_id="p2")
    broken = Persona.model_construct(id="p1", name="Broken", profile=None)
    with pytest.raises(EvolutionError) as raised:
        evaluate_promotion(
            broken,
            candidate,
            _holdout_rows(),
            1,
            fitness_cut=CUT,
            as_of=PROMOTION_AS_OF,
        )
    assert raised.value.code == "promotion_invalid"
    assert "incumbent" in str(raised.value)
    assert "profile" in str(raised.value)


def test_a_cut_at_or_after_the_promotion_instant_is_refused() -> None:
    incumbent = build_persona(profile=_profile(), name="Incumbent", persona_id="p1")
    candidate = build_persona(profile=_profile(), name="Candidate", persona_id="p2")
    with pytest.raises(EvolutionError) as raised:
        evaluate_promotion(
            incumbent,
            candidate,
            _holdout_rows(),
            1,
            fitness_cut=PROMOTION_AS_OF,
            as_of=PROMOTION_AS_OF,
        )
    assert raised.value.code == "window_invalid"
    assert PROMOTION_AS_OF.isoformat() in str(raised.value)
