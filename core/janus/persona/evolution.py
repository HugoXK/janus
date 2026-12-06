"""Walk-forward fitness windows for evolved personas.

The epic's safety gate is "no persona is promoted without held-out evidence",
so the score a promotion compares must come from a window the candidate could
not have been fitted on. This module is the pure part of that gate: it splits a
scenario set at an explicit instant and scores one persona on the rows a caller
is allowed to read.

Contract
--------
- ``split_windows(scenarios, as_of, holdout_fraction)`` cuts by
  ``resolved_at``: a row resolved at or before ``as_of`` is training data, a row
  resolved after it is held out. Neither window ever contains a row from the
  other side, so the same ``as_of`` gives the same split.
- ``holdout_fraction`` is the **minimum share of the sample that must be held
  out** for the split to be usable. That is a safety floor, not a sizing knob:
  a sample with too little held-out evidence cannot support a promotion
  decision, so the split is refused instead of silently reported. Values at or
  outside ``(0, 1)`` are rejected, as is a split whose holdout is empty.
- ``fitness(scenarios, persona, as_of)`` scores only rows resolved at or before
  ``as_of``; a row resolved after the cut cannot change the score, its ``n`` or
  the canonical JSON. The score is ``1 - brier`` (higher is better, range
  ``[0, 1]``), computed with the same tournament probability function used
  elsewhere, so no new scoring model is introduced here.
- No RNG and no wall clock is read: the same fixture, persona and ``as_of``
  produce byte-identical JSON.

Operational cost: one probability evaluation per row in the window, in memory.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from ..forecast.calibration import brier_score, log_loss
from ..memory.models import Persona
from .tournament import TournamentScenario, persona_probability


class EvolutionError(ValueError):
    """A fitness window or score that cannot be trusted, with a stable code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _require_aware(value: Any, name: str) -> None:
    if not isinstance(value, datetime):
        raise EvolutionError(
            "window_invalid",
            f"{name} must be a datetime, got {type(value).__name__}",
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise EvolutionError(
            "window_invalid", f"{name} {value.isoformat()} must be timezone-aware"
        )


def split_windows(
    scenarios: Sequence[TournamentScenario],
    as_of: datetime,
    holdout_fraction: float = 0.25,
) -> tuple[list[TournamentScenario], list[TournamentScenario]]:
    """Cut ``scenarios`` at ``as_of`` into ``(train, holdout)``.

    ``train`` holds every row resolved at or before ``as_of``; ``holdout``
    holds every row resolved after it. ``holdout_fraction`` is the minimum
    share of the whole sample the holdout must carry.
    """

    _require_aware(as_of, "as_of")
    if isinstance(holdout_fraction, bool) or not isinstance(
        holdout_fraction, (int, float)
    ):
        raise EvolutionError(
            "window_invalid",
            f"holdout_fraction {holdout_fraction!r} must be a number in (0, 1)",
        )
    if not 0 < holdout_fraction < 1:
        raise EvolutionError(
            "window_invalid",
            f"holdout_fraction {holdout_fraction!r} must be strictly between 0 and 1",
        )
    if not scenarios:
        raise EvolutionError(
            "window_invalid",
            f"no scenarios to split at as_of {as_of.isoformat()}",
        )

    ordered = sorted(scenarios, key=lambda scenario: (scenario.resolved_at, scenario.id))
    train = [scenario for scenario in ordered if scenario.resolved_at <= as_of]
    holdout = [scenario for scenario in ordered if scenario.resolved_at > as_of]
    if not holdout:
        raise EvolutionError(
            "holdout_empty",
            f"no scenario resolves after as_of {as_of.isoformat()}",
        )
    if not train:
        raise EvolutionError(
            "train_empty",
            f"no scenario resolves at or before as_of {as_of.isoformat()}",
        )
    share = len(holdout) / len(ordered)
    if share < holdout_fraction:
        raise EvolutionError(
            "holdout_too_small",
            f"holdout share {share:.3f} of {len(ordered)} rows is below "
            f"holdout_fraction {holdout_fraction!r}; at least that share must "
            "be held out",
        )
    return train, holdout


def fitness(
    scenarios: Sequence[TournamentScenario], persona: Persona, as_of: datetime
) -> dict[str, Any]:
    """Score ``persona`` over the rows resolved at or before ``as_of``.

    Reads no row resolved after the cut, so appending one cannot change the
    returned JSON. ``score`` is ``1 - brier``: higher is better, in ``[0, 1]``.
    """

    _require_aware(as_of, "as_of")
    if not scenarios:
        raise EvolutionError(
            "window_invalid", f"no scenarios to score at as_of {as_of.isoformat()}"
        )
    window = [
        scenario for scenario in scenarios if scenario.resolved_at <= as_of
    ]
    if not window:
        raise EvolutionError(
            "window_empty",
            f"no scenario resolves at or before as_of {as_of.isoformat()}",
        )
    probabilities = [
        persona_probability(scenario.features, persona) for scenario in window
    ]
    outcomes = [scenario.outcome for scenario in window]
    brier = brier_score(probabilities, outcomes)
    return {
        "persona_id": persona.id,
        "n": len(window),
        "brier": float(brier),
        "log_loss": float(log_loss(probabilities, outcomes)),
        "score": float(1.0 - brier),
    }
