from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from janus.memory.models import Persona
from janus.memory.store import JanusStore
from janus.persona import evolution
from janus.persona.evolution import EvolutionError, evaluate_promotion, fitness, split_windows
from janus.persona.lineage import persona_digest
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


CUT = datetime(2026, 1, 1, tzinfo=timezone.utc)
PROMOTION_AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _persona_with(contrarian: float, persona_id: str):
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile["contrarian"] = contrarian
    return build_persona(profile=profile, name=f"contrarian-{contrarian}", persona_id=persona_id)


def _promotion(incumbent, candidate, seed: int = 7):
    return evaluate_promotion(
        incumbent,
        candidate,
        _scenarios(),
        seed,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )


def test_promotion_shape() -> None:
    candidate = _persona_with(1.0, "cand")
    record = _promotion(_persona_with(0.0, "inc"), candidate)

    assert set(record.to_dict()) == {
        "winner",
        "decision",
        "incumbent_id",
        "candidate_id",
        "heldout_delta",
        "seed",
        "persona_digest",
        "fitness_cut",
        "as_of",
    }
    assert (record.incumbent_id, record.candidate_id) == ("inc", "cand")
    assert record.persona_digest == persona_digest(candidate)
    assert record.seed == 7
    assert record.fitness_cut == CUT.isoformat()
    assert record.as_of == PROMOTION_AS_OF.isoformat()


def test_no_promotion_keeps_the_incumbent_in_the_store() -> None:
    store = JanusStore(":memory:")
    incumbent = _persona_with(1.0, "inc")
    store.insert_persona(incumbent)
    before = (len(store.list_personas()), persona_digest(store.get_persona("inc")))

    record = _promotion(incumbent, _persona_with(0.0, "cand"))

    after = (len(store.list_personas()), persona_digest(store.get_persona("inc")))
    assert record.decision == "no_promotion"
    assert record.winner == "incumbent"
    assert record.heldout_delta < 0
    assert before == after


def test_promote_needs_a_strict_holdout_win() -> None:
    record = _promotion(_persona_with(0.0, "inc"), _persona_with(1.0, "cand"))

    assert record.decision == "promote"
    assert record.winner == "candidate"
    assert record.heldout_delta > 0


def test_a_tie_is_not_a_promotion() -> None:
    record = _promotion(_persona_with(0.5, "inc"), _persona_with(0.5, "cand"))

    assert record.heldout_delta == 0.0
    assert record.decision == "no_promotion"
    assert record.winner == "incumbent"


def test_promotion_deterministic() -> None:
    incumbent, candidate = _persona_with(0.0, "inc"), _persona_with(1.0, "cand")
    first = _digest(_promotion(incumbent, candidate).to_dict())
    second = _digest(_promotion(incumbent, candidate).to_dict())

    assert first == second


def test_promotion_names_the_input_that_cannot_be_scored() -> None:
    late = datetime(2026, 3, 1, tzinfo=timezone.utc)
    with pytest.raises(EvolutionError) as empty:
        evaluate_promotion(
            _persona_with(0.5, "inc"), _persona_with(0.5, "cand"), _scenarios(), 1,
            fitness_cut=PROMOTION_AS_OF, as_of=late,
        )
    assert empty.value.code == "holdout_empty"
    assert late.isoformat() in str(empty.value)

    broken = Persona.model_construct(id="inc", name=None, profile={}, weights={})
    with pytest.raises(EvolutionError) as digest:
        evaluate_promotion(
            broken, _persona_with(0.5, "cand"), _scenarios(), 1,
            fitness_cut=CUT, as_of=PROMOTION_AS_OF,
        )
    assert digest.value.code == "persona_invalid"
    assert "incumbent" in str(digest.value)


def _scenario(
    scenario_id: str, resolved_at: datetime, *, rsi: float, outcome: float
) -> TournamentScenario:
    return TournamentScenario(
        id=scenario_id,
        entity_id="ACME",
        as_of=datetime(2025, 12, 1, tzinfo=timezone.utc),
        resolved_at=resolved_at,
        outcome=outcome,
        features={"rsi_14": rsi, "return_21d": 0.0, "breadth": 0.5},
        realized_return=0.0,
    )


def test_the_module_docstring_names_the_promotion_gate() -> None:
    """#645: the contract names the gate and its exclusive left edge."""

    docstring = evolution.__doc__ or ""
    assert "evaluate_promotion" in docstring
    assert "(fitness_cut, as_of]" in docstring


def test_a_row_resolved_exactly_at_the_fitness_cut_is_not_scored() -> None:
    """#645: a row at the cut is fitting data, so it cannot change the verdict."""

    incumbent = _persona_with(0.0, "inc")
    candidate = _persona_with(1.0, "cand")
    at_cut = _scenario("at-cut", CUT, rsi=100.0, outcome=1.0)
    in_window = _scenario("in-window", CUT + timedelta(days=1), rsi=100.0, outcome=0.0)

    window_only = evaluate_promotion(
        incumbent,
        candidate,
        [in_window],
        1,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )
    with_the_cut = evaluate_promotion(
        incumbent,
        candidate,
        [at_cut, in_window],
        1,
        fitness_cut=CUT,
        as_of=PROMOTION_AS_OF,
    )

    assert window_only.decision == "no_promotion"
    assert with_the_cut.heldout_delta == pytest.approx(window_only.heldout_delta)
    assert (with_the_cut.winner, with_the_cut.decision) == (
        window_only.winner,
        window_only.decision,
    )


@pytest.mark.parametrize("seed", [True, "7"])
def test_a_bool_or_non_int_seed_is_refused(seed: object) -> None:
    """#645: ``True`` and ``"7"`` must not be echoed as an int seed."""

    with pytest.raises(EvolutionError) as raised:
        evaluate_promotion(
            _persona_with(0.5, "inc"),
            _persona_with(0.5, "cand"),
            _scenarios(),
            seed,  # type: ignore[arg-type]
            fitness_cut=CUT,
            as_of=PROMOTION_AS_OF,
        )

    assert raised.value.code == "seed_invalid"
    assert repr(seed) in str(raised.value)


def test_a_fitness_cut_after_as_of_is_refused() -> None:
    """#645: a cut after ``as_of`` names both instants instead of going empty."""

    with pytest.raises(EvolutionError) as raised:
        evaluate_promotion(
            _persona_with(0.5, "inc"),
            _persona_with(0.5, "cand"),
            _scenarios(),
            1,
            fitness_cut=PROMOTION_AS_OF,
            as_of=CUT,
        )

    assert raised.value.code == "window_invalid"
    assert PROMOTION_AS_OF.isoformat() in str(raised.value)
    assert CUT.isoformat() in str(raised.value)
