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

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from ..forecast.calibration import brier_score, log_loss
from ..memory.models import Persona
from .lineage import persona_digest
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


@dataclass(frozen=True)
class Promotion:
    """The decision a held-out comparison of two personas produced.

    ``decision`` is ``"promote"`` only on a strict improvement (``heldout_delta
    > 0``); a tie or a loss is ``"no_promotion"`` and leaves the incumbent as
    ``winner``. Every field is a pure function of the inputs, so two runs over
    the same fixture, seed and ``as_of`` serialise byte-identically through
    :meth:`to_json` — no RNG, no wall clock, no store read.
    """

    decision: str
    winner: str
    incumbent_id: str
    candidate_id: str
    heldout_delta: float
    seed: int
    persona_digest: str
    incumbent_digest: str
    incumbent_score: float
    candidate_score: float
    holdout_n: int
    fitness_cut: str
    as_of: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "winner": self.winner,
            "incumbent_id": self.incumbent_id,
            "candidate_id": self.candidate_id,
            "heldout_delta": self.heldout_delta,
            "seed": self.seed,
            "persona_digest": self.persona_digest,
            "incumbent_digest": self.incumbent_digest,
            "incumbent_score": self.incumbent_score,
            "candidate_score": self.candidate_score,
            "holdout_n": self.holdout_n,
            "fitness_cut": self.fitness_cut,
            "as_of": self.as_of,
        }

    def to_json(self) -> str:
        """Canonical JSON: sorted keys, no spaces, no wall clock."""

        return json.dumps(
            self.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )


def _persona_digest_for(persona: Any, name: str) -> str:
    """``persona_digest`` with an :class:`EvolutionError` that names the input."""

    if not isinstance(persona, Persona):
        raise EvolutionError(
            "promotion_invalid",
            f"{name} must be a Persona, got {type(persona).__name__}",
        )
    try:
        return persona_digest(persona)
    except ValueError as exc:
        raise EvolutionError(
            "promotion_invalid", f"{name} has no digest: {exc}"
        ) from exc


def evaluate_promotion(
    incumbent: Persona,
    candidate: Persona,
    holdout: Sequence[TournamentScenario],
    seed: int,
    *,
    fitness_cut: datetime,
    as_of: datetime,
) -> Promotion:
    """Decide whether ``candidate`` beats ``incumbent`` on held-out evidence.

    Only rows resolved strictly after ``fitness_cut`` and at or before ``as_of``
    are scored, so the comparison cannot read the rows the candidate was fitted
    on. Promotion needs a strict improvement: a tie is ``no_promotion``.

    The decision is computed before anything else happens — this function takes
    no store and writes nothing, so a caller that persists a promotion must do
    it after this returns.
    """

    _require_aware(fitness_cut, "fitness_cut")
    _require_aware(as_of, "as_of")
    if fitness_cut >= as_of:
        raise EvolutionError(
            "window_invalid",
            f"fitness_cut {fitness_cut.isoformat()} must be before as_of "
            f"{as_of.isoformat()}",
        )
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise EvolutionError(
            "promotion_invalid", f"seed must be an int, got {type(seed).__name__}"
        )

    incumbent_digest = _persona_digest_for(incumbent, "incumbent")
    candidate_digest = _persona_digest_for(candidate, "candidate")

    window = sorted(
        (
            scenario
            for scenario in holdout
            if fitness_cut < scenario.resolved_at <= as_of
        ),
        key=lambda scenario: (scenario.resolved_at, scenario.id),
    )
    if not window:
        raise EvolutionError(
            "holdout_empty",
            f"no scenario resolves after fitness_cut "
            f"{fitness_cut.isoformat()} and at or before as_of "
            f"{as_of.isoformat()}",
        )

    incumbent_score = float(fitness(window, incumbent, as_of)["score"])
    candidate_score = float(fitness(window, candidate, as_of)["score"])
    delta = candidate_score - incumbent_score
    decision = "promote" if delta > 0 else "no_promotion"
    return Promotion(
        decision=decision,
        winner=candidate.id if decision == "promote" else incumbent.id,
        incumbent_id=incumbent.id,
        candidate_id=candidate.id,
        heldout_delta=delta,
        seed=seed,
        persona_digest=candidate_digest,
        incumbent_digest=incumbent_digest,
        incumbent_score=incumbent_score,
        candidate_score=candidate_score,
        holdout_n=len(window),
        fitness_cut=fitness_cut.isoformat(),
        as_of=as_of.isoformat(),
    )
