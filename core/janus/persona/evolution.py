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

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from ..forecast.calibration import brier_score, log_loss
from ..memory.models import Persona
from .lineage import persona_digest
from .profile import DIMENSIONS
from .tournament import TournamentScenario, persona_probability
from .weighting import FEATURE_DIMENSIONS, PersonaPolicy

if TYPE_CHECKING:
    from ..memory.store import JanusStore


class EvolutionError(ValueError):
    """A fitness window or score that cannot be trusted, with a stable code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        # The CLI renders the code itself, so `str(exc)` would repeat it.
        self.detail = detail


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


EVOLUTION_EXTRA = "evolution"
AGENTDESCENT_MINIMUM = "0.11"


def require_agentdescent() -> Any:
    """Import the optional AgentDescent package or refuse with a stable code.

    ``import janus`` never imports it, so a plain install keeps working. Only a
    caller that explicitly asks the AgentDescent proposer pays the import and
    receives the typed failure when the extra is absent.
    """

    try:
        import agentdescent
    except ImportError as exc:
        raise EvolutionError(
            "dependency_missing",
            "AgentDescent is not installed; install "
            f"agentdescent>={AGENTDESCENT_MINIMUM} (or the janus-market"
            f"[{EVOLUTION_EXTRA}] extra with uv sync --extra {EVOLUTION_EXTRA}) "
            f"to use --proposer agentdescent, or pass --candidate",
        ) from exc
    return agentdescent


AGENTDESCENT_MIN_TASKS = 4
AGENTDESCENT_STEP = 0.1


def _validated_profile(payload: Any, *, source: str) -> dict[str, float]:
    """Validate a profile artifact and return its keys in DIMENSIONS order."""

    if not isinstance(payload, Mapping):
        raise EvolutionError(
            "agentdescent_unmappable",
            f"{source} must be a JSON object, got {type(payload).__name__}",
        )
    keys = set(payload)
    if keys != set(DIMENSIONS):
        missing = sorted(set(DIMENSIONS) - keys)
        extra = sorted(str(key) for key in keys - set(DIMENSIONS))
        raise EvolutionError(
            "agentdescent_unmappable",
            f"{source} keys must be exactly DIMENSIONS; missing={missing} extra={extra}",
        )
    profile: dict[str, float] = {}
    for dimension in DIMENSIONS:
        raw = payload[dimension]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise EvolutionError(
                "agentdescent_unmappable",
                f"{source}[{dimension!r}] must be a finite number in [0, 1], got {raw!r}",
            )
        value = float(raw)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise EvolutionError(
                "agentdescent_unmappable",
                f"{source}[{dimension!r}] must be a finite number in [0, 1], got {raw!r}",
            )
        profile[dimension] = value
    return profile


def _parse_profile_artifact(rendered: Any) -> dict[str, float]:
    if not isinstance(rendered, str):
        raise EvolutionError(
            "agentdescent_unmappable",
            f"rendered artifact must be text, got {type(rendered).__name__}",
        )
    try:
        parsed = json.loads(rendered)
    except (TypeError, ValueError) as exc:
        raise EvolutionError(
            "agentdescent_unmappable", f"rendered artifact is not JSON: {exc}"
        ) from exc
    return _validated_profile(parsed, source="rendered profile")


def agentdescent_artifact(profile: Mapping[str, Any]) -> str:
    """The canonical profile JSON text used as AgentDescent's artifact."""

    return json.dumps(
        _validated_profile(profile, source="profile"),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def candidate_from_agentdescent(
    result: Any, incumbent: Persona, *, as_of: datetime
) -> Persona:
    """Map an AgentDescent result to a candidate without mutating the incumbent.

    Reads only ``rendered``, ``error``, ``final_reward``, ``initial_reward``,
    ``stop_reason`` and ``len(history)``; the rendered digest covers the
    canonical profile JSON, so reordered keys map to the same persona digest.
    """

    if result.error is not None:
        raise EvolutionError("agentdescent_failed", str(result.error))
    profile = _parse_profile_artifact(result.rendered)
    rendered = agentdescent_artifact(profile)
    public_version = incumbent.version.split("+", 1)[0].strip()
    if not public_version:
        raise EvolutionError(
            "version_invalid",
            f"incumbent {incumbent.id} has no public version in {incumbent.version!r}",
        )
    rules = dict(incumbent.rules)
    rules["agentdescent"] = {
        "rendered_digest": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
        "final_reward": float(result.final_reward),
        "initial_reward": result.initial_reward,
        "stop_reason": str(result.stop_reason),
        "rounds": len(result.history),
    }
    return Persona(
        id=f"{incumbent.id}@agentdescent",
        name=f"{incumbent.name} (AgentDescent)",
        profile=profile,
        weights=PersonaPolicy(profile).feature_weights(),
        rules=rules,
        version=public_version,
        created_at=as_of,
    )


def agentdescent_tasks(
    scenarios: Sequence[TournamentScenario], *, fitness_cut: datetime
) -> list[Any]:
    """Build AgentDescent tasks from training rows only (resolved_at <= cut)."""

    _require_aware(fitness_cut, "fitness_cut")
    rows = sorted(
        (scenario for scenario in scenarios if scenario.resolved_at <= fitness_cut),
        key=lambda scenario: scenario.id,
    )
    if len(rows) < AGENTDESCENT_MIN_TASKS:
        raise EvolutionError(
            "agentdescent_tasks_invalid",
            f"need at least {AGENTDESCENT_MIN_TASKS} training scenarios resolved "
            f"at or before {fitness_cut.isoformat()}, got {len(rows)}",
        )
    ids = [scenario.id for scenario in rows]
    if len(ids) != len(set(ids)):
        duplicates = sorted({sid for sid in ids if ids.count(sid) > 1})
        raise EvolutionError(
            "agentdescent_tasks_invalid", f"duplicate training scenario ids: {duplicates}"
        )
    module = require_agentdescent()
    tasks = []
    for scenario in rows:
        prompt = json.dumps(
            scenario.features, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        tasks.append(
            module.Task(
                id=scenario.id,
                prompt=prompt,
                meta={"features": dict(scenario.features), "outcome": scenario.outcome},
            )
        )
    return tasks


def agentdescent_run(rendered: str, task: Any) -> str:
    """Offline AgentDescent run callable: probability of the rendered profile."""

    profile = _parse_profile_artifact(rendered)
    probe = Persona(
        id="agentdescent-probe",
        name="agentdescent-probe",
        profile=profile,
        weights=PersonaPolicy(profile).feature_weights(),
    )
    return _canonical({"probability": float(persona_probability(task.meta["features"], probe))})


def agentdescent_reward(task: Any, output: str) -> float:
    """Offline AgentDescent reward: Brier score against the scenario outcome."""

    probability = float(json.loads(output)["probability"])
    return 1.0 - (probability - float(task.meta["outcome"])) ** 2


def agentdescent_propose(rendered: str, task: Any, output: str, reward: float) -> str | None:
    """Offline deterministic proposer: one bounded step on one dimension."""

    profile = _parse_profile_artifact(rendered)
    mapped = [
        (abs(float(value)), str(feature), FEATURE_DIMENSIONS[str(feature)])
        for feature, value in task.meta["features"].items()
        if str(feature) in FEATURE_DIMENSIONS
    ]
    if not mapped:
        return None
    mapped.sort(key=lambda item: (-item[0], item[1], item[2]))
    dimension = mapped[0][2]
    baseline = float(reward)
    best_text: str | None = None
    best_reward = baseline
    for step in (AGENTDESCENT_STEP, -AGENTDESCENT_STEP):
        trial = dict(profile)
        trial[dimension] = min(1.0, max(0.0, profile[dimension] + step))
        trial_text = agentdescent_artifact(trial)
        trial_reward = agentdescent_reward(task, agentdescent_run(trial_text, task))
        if trial_reward > best_reward:
            best_reward = trial_reward
            best_text = trial_text
    return best_text


def _require_instant(value: Any, name: str) -> datetime:
    _require_aware(value, name)
    return value


def _canonical(payload: Mapping[str, Any]) -> str:
    try:
        return json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except ValueError as exc:  # NaN/Infinity cannot be a reportable artifact
        raise EvolutionError("report_invalid", str(exc)) from exc


@dataclass(frozen=True)
class EvolutionReport:
    """One reproducible evolution run, with the gate and the versioned artifact.

    ``persona_digest`` is the candidate's canonical identity (the thing the
    gate scored); ``versioned_digest`` is the new store version this run would
    write, including its parent and evolution rules. ``artifact_digest`` is the
    sha256 of every other field, so two runs over the same fixture agree byte
    for byte and a changed field changes the digest.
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
    train_n: int
    holdout_n: int
    ignored_n: int
    incumbent_score: float
    candidate_score: float
    versioned_id: str
    versioned_version: str
    versioned_digest: str
    artifact_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return _canonical(self.to_dict())


def _versioned_persona(
    incumbent: Persona,
    candidate: Persona,
    *,
    digest: str,
    heldout_delta: float,
    fitness_cut: datetime,
    as_of: datetime,
    seed: int,
    incumbent_score: float,
    candidate_score: float,
) -> Persona:
    """The new persona version a promotion writes.

    The id and version are derived from the candidate digest, so the same run
    always addresses the same row and a second run is idempotent instead of a
    duplicate or a primary-key error. ``created_at`` is the run's ``as_of``,
    never the wall clock, so the stored digest is reproducible.
    """

    prefix = digest[:12]
    rules = dict(candidate.rules)
    rules["parent_id"] = incumbent.id
    # The lineage table's `fitness` is restricted to its own metrics, so the
    # held-out score lives in the evolution record instead of inventing one.
    rules["evolution"] = {
        "heldout_delta": float(heldout_delta),
        "incumbent_score": float(incumbent_score),
        "candidate_score": float(candidate_score),
        "fitness_cut": fitness_cut.isoformat(),
        "as_of": as_of.isoformat(),
        "seed": seed,
    }
    # A promotion of an already-promoted persona must not append to the whole
    # version: a second one would mint ``0.1.0+<a>+<b>``, and a PEP 440 version
    # has exactly one local separator. The local segment therefore names this
    # promotion only; the chain lives in the id and in ``rules["parent_id"]``.
    public_version = incumbent.version.split("+", 1)[0].strip()
    if not public_version:
        raise EvolutionError(
            "version_invalid",
            f"incumbent {incumbent.id} has no public version in {incumbent.version!r}",
        )
    return Persona(
        id=f"{incumbent.id}@{prefix}",
        name=candidate.name,
        profile=dict(candidate.profile),
        weights=dict(candidate.weights),
        rules=rules,
        version=f"{public_version}+{prefix}",
        created_at=as_of,
    )


def evolve(
    incumbent: Persona,
    candidate: Persona,
    scenarios: Sequence[TournamentScenario],
    seed: int,
    *,
    fitness_cut: datetime,
    as_of: datetime,
) -> EvolutionReport:
    """Run the held-out gate and return the reproducible evolution artifact.

    ``fitness_cut`` ends the fitting window and ``as_of`` ends the evaluation
    window, so the holdout is ``(fitness_cut, as_of]`` -- the same right-open
    interval :func:`evaluate_promotion` scores. A row resolved after ``as_of``
    is counted in ``ignored_n`` and never scored. No store is touched and no
    clock is read.
    """

    _require_instant(fitness_cut, "fitness_cut")
    _require_instant(as_of, "as_of")
    train = [scenario for scenario in scenarios if scenario.resolved_at <= fitness_cut]
    if not train:
        raise EvolutionError(
            "train_empty",
            f"no scenario resolves at or before fitness_cut {fitness_cut.isoformat()}",
        )
    ignored = [scenario for scenario in scenarios if scenario.resolved_at > as_of]
    promotion = evaluate_promotion(
        incumbent,
        candidate,
        scenarios,
        seed,
        fitness_cut=fitness_cut,
        as_of=as_of,
    )
    window = [
        scenario
        for scenario in scenarios
        if fitness_cut < scenario.resolved_at <= as_of
    ]
    incumbent_score = fitness(window, incumbent, as_of)["score"]
    candidate_score = fitness(window, candidate, as_of)["score"]
    versioned = _versioned_persona(
        incumbent,
        candidate,
        digest=promotion.persona_digest,
        heldout_delta=promotion.heldout_delta,
        fitness_cut=fitness_cut,
        as_of=as_of,
        seed=seed,
        incumbent_score=incumbent_score,
        candidate_score=candidate_score,
    )
    payload: dict[str, Any] = {
        "winner": promotion.winner,
        "decision": promotion.decision,
        "incumbent_id": promotion.incumbent_id,
        "candidate_id": promotion.candidate_id,
        "heldout_delta": promotion.heldout_delta,
        "seed": promotion.seed,
        "persona_digest": promotion.persona_digest,
        "fitness_cut": promotion.fitness_cut,
        "as_of": promotion.as_of,
        "train_n": len(train),
        "holdout_n": len(window),
        "ignored_n": len(ignored),
        "incumbent_score": float(incumbent_score),
        "candidate_score": float(candidate_score),
        "versioned_id": versioned.id,
        "versioned_version": versioned.version,
        "versioned_digest": persona_digest(versioned),
    }
    payload["artifact_digest"] = hashlib.sha256(
        _canonical(payload).encode("utf-8")
    ).hexdigest()
    return EvolutionReport(**payload)


def promote(
    store: "JanusStore",
    incumbent: Persona,
    candidate: Persona,
    report: EvolutionReport,
) -> dict[str, Any]:
    """Write the promoted version, idempotently.

    A ``no_promotion`` report writes nothing and is refused here so a caller
    cannot mistake "the incumbent stays" for "a version was written". When the
    run promoted, the row is derived from the report; an existing row with the
    same id but a different digest is a named conflict rather than an overwrite.
    """

    if report.decision != "promote":
        raise EvolutionError(
            "not_promoted",
            f"no version written: {report.incumbent_id} stays after a "
            f"{report.decision} decision",
        )
    versioned = _versioned_persona(
        incumbent,
        candidate,
        digest=report.persona_digest,
        heldout_delta=report.heldout_delta,
        fitness_cut=_require_instant(
            datetime.fromisoformat(report.fitness_cut), "fitness_cut"
        ),
        as_of=_require_instant(datetime.fromisoformat(report.as_of), "as_of"),
        seed=report.seed,
        incumbent_score=report.incumbent_score,
        candidate_score=report.candidate_score,
    )
    digest = persona_digest(versioned)
    if digest != report.versioned_digest:
        raise EvolutionError(
            "report_invalid",
            f"report names {report.versioned_digest} but the candidate yields "
            f"{digest}",
        )
    existing = store.get_persona(versioned.id)
    if existing is None:
        store.insert_persona(versioned)
        created = True
    elif persona_digest(existing) == digest:
        created = False
    else:
        raise EvolutionError(
            "promotion_conflict",
            f"persona {versioned.id} already exists with a different digest",
        )
    return {
        "id": versioned.id,
        "version": versioned.version,
        "digest": digest,
        "created": created,
    }
