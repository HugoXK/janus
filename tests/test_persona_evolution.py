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
