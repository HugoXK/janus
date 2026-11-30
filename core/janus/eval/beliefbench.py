from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from ..forecast.calibration import (
    brier_score,
    expected_calibration_error,
    log_loss,
)


REGIMES: tuple[str, ...] = ("risk-on", "risk-off", "mixed")

PACK_MIN_SCENARIOS = 100
PACK_MIN_HORIZONS = 5
PACK_MIN_SCENARIOS_PER_HORIZON = 10
PACK_MIN_TAGS = 6
PACK_MIN_SCENARIOS_PER_TAG = 8


class BeliefBenchPackError(ValueError):
    """A scenario pack is malformed or breaks the coverage rule."""


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True)
class Scenario:
    """A historical as-of question with a later resolution."""

    id: str
    entity_id: str
    as_of: datetime
    resolved_at: datetime
    question: str
    resolution: dict[str, Any]
    horizon: str = "1M"
    tags: tuple[str, ...] = ()
    regime: str = "mixed"

    def __post_init__(self) -> None:
        # A tag is a label, not a slot: a repeat inside one scenario must not pad
        # the per-tag coverage rule or weight that scenario twice in `by_tag`.
        object.__setattr__(self, "tags", tuple(dict.fromkeys(self.tags)))
        _require_aware(self.as_of, "as_of")
        _require_aware(self.resolved_at, "resolved_at")
        if self.resolved_at <= self.as_of:
            raise ValueError("resolved_at must be after as_of")
        if self.regime not in REGIMES:
            raise ValueError(
                f"regime must be one of {', '.join(REGIMES)}, got {self.regime!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "entity_id": self.entity_id,
            "as_of": self.as_of.isoformat(),
            "resolved_at": self.resolved_at.isoformat(),
            "question": self.question,
            "resolution": self.resolution,
            "horizon": self.horizon,
            "tags": list(self.tags),
            "regime": self.regime,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Scenario":
        return cls(
            id=payload["id"],
            entity_id=payload["entity_id"],
            as_of=datetime.fromisoformat(payload["as_of"]),
            resolved_at=datetime.fromisoformat(payload["resolved_at"]),
            question=payload["question"],
            resolution=dict(payload.get("resolution", {})),
            horizon=payload.get("horizon", "1M"),
            tags=tuple(payload.get("tags", ())),
            regime=payload.get("regime", "mixed"),
        )


@dataclass(frozen=True)
class ScenarioResult:
    scenario_id: str
    probability: float
    outcome: float
    evidence: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BenchmarkReport:
    n: int
    brier: float
    log_loss: float
    ece: float
    directional_accuracy: float
    citation_coverage: float
    by_horizon: dict[str, dict[str, float]]
    by_tag: dict[str, dict[str, float]]


@dataclass
class BeliefBench:
    """Lookahead-free evaluation harness.

    The runner receives a ``Scenario`` and must answer using only the evidence
    available at ``scenario.as_of``. The harness validates the probabilities,
    outcomes, and resolution times; it does not inspect the runner's internals.
    """

    scenarios: list[Scenario] = field(default_factory=list)
    pack_id: str = ""
    provenance: dict[str, Any] = field(default_factory=dict)

    def add(self, scenario: Scenario) -> None:
        if any(existing.id == scenario.id for existing in self.scenarios):
            raise ValueError(f"duplicate scenario id: {scenario.id}")
        self.scenarios.append(scenario)

    def __len__(self) -> int:
        return len(self.scenarios)

    def run(self, runner: Callable[[Scenario], ScenarioResult]) -> BenchmarkReport:
        if not self.scenarios:
            raise ValueError("no scenarios")
        results: list[ScenarioResult] = []
        for scenario in self.scenarios:
            result = runner(scenario)
            if result.scenario_id != scenario.id:
                raise ValueError(
                    f"runner returned {result.scenario_id!r} for {scenario.id!r}"
                )
            if not 0.0 <= result.probability <= 1.0:
                raise ValueError(f"probability out of range for {scenario.id}")
            if result.outcome not in (0.0, 1.0):
                raise ValueError(f"outcome must be 0 or 1 for {scenario.id}")
            results.append(result)

        probabilities = [result.probability for result in results]
        outcomes = [result.outcome for result in results]
        return BenchmarkReport(
            n=len(results),
            brier=brier_score(probabilities, outcomes),
            log_loss=log_loss(probabilities, outcomes),
            ece=expected_calibration_error(probabilities, outcomes),
            directional_accuracy=sum(
                1
                for result in results
                if (result.probability >= 0.5) == bool(result.outcome)
            )
            / len(results),
            citation_coverage=sum(1 for result in results if result.evidence)
            / len(results),
            by_horizon=self._slice(
                results, {scenario.id: scenario.horizon for scenario in self.scenarios}
            ),
            by_tag=self._slice_by_tag(
                results, {scenario.id: scenario.tags for scenario in self.scenarios}
            ),
        )

    @staticmethod
    def _metrics(results: Sequence[ScenarioResult]) -> dict[str, float]:
        probabilities = [result.probability for result in results]
        outcomes = [result.outcome for result in results]
        return {
            "n": float(len(results)),
            "brier": brier_score(probabilities, outcomes),
            "ece": expected_calibration_error(probabilities, outcomes),
            "directional_accuracy": sum(
                1
                for result in results
                if (result.probability >= 0.5) == bool(result.outcome)
            )
            / len(results),
            "citation_coverage": sum(1 for result in results if result.evidence)
            / len(results),
        }

    @classmethod
    def _slice(
        cls,
        results: Sequence[ScenarioResult],
        labels: dict[str, str],
    ) -> dict[str, dict[str, float]]:
        groups: dict[str, list[ScenarioResult]] = {}
        for result in results:
            groups.setdefault(labels.get(result.scenario_id, "unknown"), []).append(result)
        return {name: cls._metrics(group) for name, group in groups.items()}

    @classmethod
    def _slice_by_tag(
        cls,
        results: Sequence[ScenarioResult],
        tags: dict[str, tuple[str, ...]],
    ) -> dict[str, dict[str, float]]:
        groups: dict[str, list[ScenarioResult]] = {}
        for result in results:
            for tag in tags.get(result.scenario_id, ("untagged",)):
                groups.setdefault(tag, []).append(result)
        return {name: cls._metrics(group) for name, group in groups.items()}

    @classmethod
    def load(cls, path: str | Path) -> "BeliefBench":
        payload = json.loads(Path(path).read_text())
        bench = cls()
        for item in payload.get("scenarios", []):
            bench.add(Scenario.from_dict(item))
        return bench

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {"scenarios": [scenario.to_dict() for scenario in self.scenarios]},
                indent=2,
                sort_keys=True,
                default=str,
            )
            + "\n"
        )
        return target

    def calibration_summary(
        self,
        probabilities: list[float],
        outcomes: list[float],
        *,
        bins: int = 10,
        subset: Optional[list[str]] = None,
    ) -> dict[str, float]:
        if subset is not None:
            selected = [
                (probability, outcome)
                for scenario, probability, outcome in zip(
                    self.scenarios, probabilities, outcomes
                )
                if scenario.id in subset
            ]
            probabilities = [probability for probability, _ in selected]
            outcomes = [outcome for _, outcome in selected]
        return {
            "brier": brier_score(probabilities, outcomes),
            "ece": expected_calibration_error(probabilities, outcomes, bins=bins),
            "n": float(len(probabilities)),
        }


def pack_coverage(bench: BeliefBench) -> dict[str, Any]:
    """Count the pack along the axes the coverage rule measures."""

    horizons: dict[str, int] = {}
    tags: dict[str, int] = {}
    regimes: dict[str, int] = {}
    for scenario in bench.scenarios:
        horizons[scenario.horizon] = horizons.get(scenario.horizon, 0) + 1
        for tag in scenario.tags:
            tags[tag] = tags.get(tag, 0) + 1
        regimes[scenario.regime] = regimes.get(scenario.regime, 0) + 1
    return {
        "scenarios": len(bench.scenarios),
        "horizons": dict(sorted(horizons.items())),
        "tags": dict(sorted(tags.items())),
        "regimes": dict(sorted(regimes.items())),
    }


def _normalized_question(question: str) -> str:
    return " ".join(question.split()).casefold()


def _check_coverage(bench: BeliefBench) -> None:
    pack = bench.pack_id or "<unnamed pack>"
    coverage = pack_coverage(bench)

    if coverage["scenarios"] < PACK_MIN_SCENARIOS:
        raise BeliefBenchPackError(
            f"pack {pack} has {coverage['scenarios']} scenarios, "
            f"needs at least {PACK_MIN_SCENARIOS}"
        )

    horizons = coverage["horizons"]
    if len(horizons) < PACK_MIN_HORIZONS:
        raise BeliefBenchPackError(
            f"pack {pack} covers {len(horizons)} horizons "
            f"({', '.join(horizons)}), needs at least {PACK_MIN_HORIZONS}"
        )
    for horizon, count in horizons.items():
        if count < PACK_MIN_SCENARIOS_PER_HORIZON:
            raise BeliefBenchPackError(
                f"pack {pack} horizon {horizon} has {count} scenarios, "
                f"needs at least {PACK_MIN_SCENARIOS_PER_HORIZON}"
            )

    tags = coverage["tags"]
    if len(tags) < PACK_MIN_TAGS:
        raise BeliefBenchPackError(
            f"pack {pack} covers {len(tags)} tags, needs at least {PACK_MIN_TAGS}"
        )
    for tag, count in tags.items():
        if count < PACK_MIN_SCENARIOS_PER_TAG:
            raise BeliefBenchPackError(
                f"pack {pack} tag {tag} has {count} scenarios, "
                f"needs at least {PACK_MIN_SCENARIOS_PER_TAG}"
            )

    if set(coverage["regimes"]) != set(REGIMES):
        raise BeliefBenchPackError(
            f"pack {pack} regimes are {sorted(coverage['regimes'])}, "
            f"needs one of {', '.join(REGIMES)} on every scenario"
        )

    seen: dict[tuple[str, datetime, str], str] = {}
    for scenario in bench.scenarios:
        key = (
            scenario.entity_id,
            scenario.as_of,
            _normalized_question(scenario.question),
        )
        first = seen.get(key)
        if first is not None:
            raise BeliefBenchPackError(
                f"pack {pack} scenarios {first!r} and {scenario.id!r} share the same "
                "(entity, as_of, normalized question)"
            )
        seen[key] = scenario.id


def load_pack(path: str | Path) -> BeliefBench:
    """Load a scenario pack, refusing one that breaks the coverage rule."""

    target = Path(path)
    try:
        payload = json.loads(target.read_text())
    except json.JSONDecodeError as exc:
        raise BeliefBenchPackError(
            f"pack {target} is not valid JSON: {exc}"
        ) from exc
    except OSError as exc:
        raise BeliefBenchPackError(f"cannot read pack {target}: {exc}") from exc

    if not isinstance(payload, dict):
        raise BeliefBenchPackError(f"pack {target} must be a JSON object")

    pack_id = payload.get("pack_id")
    if not isinstance(pack_id, str) or not pack_id:
        raise BeliefBenchPackError(f"pack {target} has no pack_id")

    provenance = payload.get("provenance")
    if not isinstance(provenance, dict) or not provenance.get("authored"):
        raise BeliefBenchPackError(f"pack {pack_id} has no provenance.authored field")
    if provenance["authored"] != "in-repo":
        raise BeliefBenchPackError(
            f"pack {pack_id} provenance is {provenance['authored']!r}; "
            "only in-repo authored scenarios are admitted"
        )

    items = payload.get("scenarios")
    if not isinstance(items, list) or not items:
        raise BeliefBenchPackError(f"pack {pack_id} has no scenarios")

    bench = BeliefBench(pack_id=pack_id, provenance=dict(provenance))
    for item in items:
        if not isinstance(item, dict):
            raise BeliefBenchPackError(f"pack {pack_id} has a non-object scenario")
        if "regime" not in item:
            raise BeliefBenchPackError(
                f"pack {pack_id} scenario {item.get('id', '<no id>')!r} has no regime"
            )
        try:
            bench.add(Scenario.from_dict(item))
        except (ValueError, KeyError) as exc:
            raise BeliefBenchPackError(
                f"pack {pack_id} scenario {item.get('id', '<no id>')!r}: {exc}"
            ) from exc

    _check_coverage(bench)
    return bench
