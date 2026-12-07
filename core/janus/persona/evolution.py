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
- ``evaluate_promotion(incumbent, candidate, holdout, seed, *, fitness_cut,
  as_of)`` scores only rows resolved in ``(fitness_cut, as_of]``: a row at the
  cut is data the candidate could already have been fitted on, so it is not
  holdout evidence. The decision is ``promote`` only when the candidate's
  holdout Brier score is strictly better. The function takes no store and
  writes nothing.
- No RNG and no wall clock is read: the same fixture, persona and ``as_of``
  produce byte-identical JSON.

Operational cost: one probability evaluation per row in the window, in memory.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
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
    """One promotion verdict: the winner, the measured delta and the cuts it used.

    ``seed`` is echoed, never read — nothing samples — and ``persona_digest`` is
    the candidate's canonical digest from :func:`janus.persona.lineage.persona_digest`
    (#573), not a second digest scheme.
    """

    winner: str
    decision: str
    incumbent_id: str
    candidate_id: str
    heldout_delta: float
    seed: int
    persona_digest: str
    fitness_cut: str
    as_of: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_promotion(
    incumbent: Persona,
    candidate: Persona,
    holdout: Sequence[TournamentScenario],
    seed: int,
    *,
    fitness_cut: datetime,
    as_of: datetime,
) -> Promotion:
    """Refuse a candidate that does not strictly beat ``incumbent`` on holdout.

    Only rows resolved in ``(fitness_cut, as_of]`` are scored; both cuts are
    echoed. The function takes no store and writes nothing, so the incumbent's
    persisted row cannot move, and a tie refuses because it is not an
    improvement.
    """

    _require_aware(fitness_cut, "fitness_cut")
    _require_aware(as_of, "as_of")
    if fitness_cut > as_of:
        raise EvolutionError(
            "window_invalid",
            f"fitness_cut {fitness_cut.isoformat()} is after as_of {as_of.isoformat()}",
        )
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise EvolutionError("seed_invalid", f"seed must be an int, got {seed!r}")

    digests: dict[str, str] = {}
    for persona, name in ((incumbent, "incumbent"), (candidate, "candidate")):
        if not persona.id:
            raise EvolutionError("persona_invalid", f"{name} has no persona id")
        try:
            digests[name] = persona_digest(persona)
        except ValueError as exc:
            raise EvolutionError("persona_invalid", f"{name} digest: {exc}") from exc
    digest = digests["candidate"]

    window = [s for s in holdout if fitness_cut < s.resolved_at <= as_of]
    if not window:
        raise EvolutionError(
            "holdout_empty",
            f"no holdout row resolves in ({fitness_cut.isoformat()}, "
            f"{as_of.isoformat()}]",
        )

    incumbent_score = fitness(window, incumbent, as_of)["score"]
    candidate_score = fitness(window, candidate, as_of)["score"]
    delta = float(candidate_score - incumbent_score)
    decision = "promote" if delta > 0 else "no_promotion"
    return Promotion(
        winner="candidate" if delta > 0 else "incumbent",
        decision=decision,
        incumbent_id=incumbent.id,
        candidate_id=candidate.id,
        heldout_delta=delta,
        seed=seed,
        persona_digest=digest,
        fitness_cut=fitness_cut.isoformat(),
        as_of=as_of.isoformat(),
    )
