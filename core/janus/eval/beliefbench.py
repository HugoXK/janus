from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .. import __version__
from ..forecast.calibration import (
    brier_score,
    expected_calibration_error,
    log_loss,
)


REGIMES: tuple[str, ...] = ("risk-on", "risk-off", "mixed")

#: The structural contamination conditions, in the words the docs use.
ANSWER_IN_EVIDENCE = "answer-in-evidence"
ANSWER_IN_QUESTION = "answer-in-question"
OVERLAPPING_CONFLICT = "overlapping-conflict"
POST_AS_OF_IMPORT = "post-as-of-import"
#: One question on both sides of the dev/holdout split is a leak, not a
#: duplicate: it lets a holdout score be read off the dev pack.
HOLDOUT_OVERLAP = "holdout-overlap"
CONTAMINATION_CONDITIONS: tuple[str, ...] = (
    ANSWER_IN_EVIDENCE,
    ANSWER_IN_QUESTION,
    OVERLAPPING_CONFLICT,
    POST_AS_OF_IMPORT,
    HOLDOUT_OVERLAP,
)

#: A pack is ``dev`` unless it says otherwise; ``holdout`` packs are refused
#: unless the caller asks for one and the digest file matches.
SPLITS: tuple[str, ...] = ("dev", "holdout")
DEFAULT_SPLIT = "dev"
HOLDOUT_DIGEST_FILENAME = "HOLDOUT.sha256"

MANIFEST_SCHEMA_VERSION = 3
SUBSET_RULE = "all scenarios in the pack, coverage rule v1"
HOLDOUT_SUBSET_RULE = "all scenarios in the holdout pack, coverage rule exempt"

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
class Evidence:
    """One document the scenario may cite at ``as_of``.

    ``observed_at`` is when the document could have been known. It is optional
    because a hand-built scenario can carry evidence without a source clock, but
    when present it is what makes the post-as_of import condition checkable.
    """

    text: str
    observed_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("evidence text must be a non-empty string")
        if self.observed_at is not None:
            _require_aware(self.observed_at, "evidence observed_at")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": self.text}
        if self.observed_at is not None:
            payload["observed_at"] = self.observed_at.isoformat()
        return payload

    @classmethod
    def from_dict(cls, payload: Any) -> "Evidence":
        if isinstance(payload, str):
            return cls(text=payload)
        if not isinstance(payload, dict):
            raise ValueError("evidence entry must be a string or an object")
        text = payload.get("text")
        if not isinstance(text, str):
            raise ValueError("evidence entry has no text")
        stamp = payload.get("observed_at")
        if stamp is None:
            return cls(text=text)
        if not isinstance(stamp, str):
            raise ValueError("evidence observed_at must be an ISO-8601 string")
        return cls(text=text, observed_at=datetime.fromisoformat(stamp))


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
    evidence: tuple[Evidence, ...] = ()
    metric: Optional[str] = None

    def __post_init__(self) -> None:
        # A tag is a label, not a slot: a repeat inside one scenario must not pad
        # the per-tag coverage rule or weight that scenario twice in `by_tag`.
        object.__setattr__(self, "tags", tuple(dict.fromkeys(self.tags)))
        object.__setattr__(
            self,
            "evidence",
            tuple(
                entry if isinstance(entry, Evidence) else Evidence.from_dict(entry)
                for entry in self.evidence
            ),
        )
        _require_aware(self.as_of, "as_of")
        _require_aware(self.resolved_at, "resolved_at")
        if self.resolved_at <= self.as_of:
            raise ValueError("resolved_at must be after as_of")
        if self.metric is not None and not isinstance(self.metric, str):
            raise ValueError("metric must be a string when present")
        if self.regime not in REGIMES:
            raise ValueError(
                f"regime must be one of {', '.join(REGIMES)}, got {self.regime!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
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
        if self.evidence:
            payload["evidence"] = [entry.to_dict() for entry in self.evidence]
        if self.metric is not None:
            payload["metric"] = self.metric
        return payload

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
            evidence=tuple(
                Evidence.from_dict(entry) for entry in payload.get("evidence", ())
            ),
            metric=payload.get("metric"),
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
    #: The pack the numbers were measured on. A score without its pack, version
    #: and split cannot be compared with another score, so the report carries
    #: them rather than leaving the reader to remember them.
    pack_id: str = ""
    version: str = ""
    split: str = DEFAULT_SPLIT

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    version: str = ""
    split: str = DEFAULT_SPLIT

    def __post_init__(self) -> None:
        if self.split not in SPLITS:
            raise ValueError(
                f"split must be one of {', '.join(SPLITS)}, got {self.split!r}"
            )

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
            pack_id=self.pack_id,
            version=self.version,
            split=self.split,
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
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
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
            + "\n",
            encoding="utf-8",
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
        "split": bench.split,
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


def _check_duplicate_keys(bench: BeliefBench) -> None:
    """Refuse two scenarios that ask the same question about the same moment.

    The key is ``(entity_id, as_of, normalized question)``. It is a property of
    the pack's content and not of its size, so it runs for both splits: a
    holdout is exempt from the coverage rule, never from this one. It lives
    beside ``_check_coverage`` rather than inside it because ``load_pack`` skips
    the coverage rule for a holdout pack, and a rule nested in that block would
    disappear with the exemption.
    """

    pack = bench.pack_id or "<unnamed pack>"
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


@dataclass(frozen=True)
class ContaminationHit:
    """One structural contamination finding, as ``(scenario, condition, field)``."""

    scenario_id: str
    condition: str
    field: str

    def to_dict(self) -> dict[str, str]:
        return {
            "scenario_id": self.scenario_id,
            "condition": self.condition,
            "field": self.field,
        }


_NUMBER_TOKEN = re.compile(r"(?<![a-z0-9_.])[-+]?\d+(?:\.\d+)?")


def _normalized(value: str) -> str:
    return " ".join(value.split()).casefold()


def _contains_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9_]){re.escape(word)}(?![a-z0-9_])", text) is not None


def _explicit_answer_text(scenario: Scenario) -> Optional[str]:
    answer = scenario.resolution.get("answer")
    if isinstance(answer, str) and answer.strip():
        return _normalized(answer)
    return None


def _answer_word(scenario: Scenario) -> Optional[str]:
    explicit = _explicit_answer_text(scenario)
    if explicit in {"up", "down"}:
        return explicit
    outcome = scenario.resolution.get("outcome")
    if outcome == 1:
        return "up"
    if outcome == 0:
        return "down"
    return None


def _number_text(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    text = format(number.normalize(), "f")
    return "0" if text in {"0", "-0"} else text


def _numeric_answer(scenario: Scenario) -> Optional[str]:
    for key in ("answer", "value"):
        if key in scenario.resolution:
            text = _number_text(scenario.resolution[key])
            if text is not None:
                return text
    return None


def _number_in(text: str, number: str) -> bool:
    target = Decimal(number)
    for match in _NUMBER_TOKEN.finditer(text):
        try:
            if Decimal(match.group(0)) == target:
                return True
        except InvalidOperation:
            continue
    return False


def _answer_in_evidence(scenario: Scenario) -> Optional[str]:
    # A number is an answer too: ``docs/BELIEFBENCH.md`` calls the field "the
    # optional normalized answer text or number", so a non-string answer is
    # matched as a whole number token (42 is not in 12.42). A string answer
    # keeps the historical normalized-substring rule.
    raw = scenario.resolution.get("answer")
    number = None if isinstance(raw, str) else _number_text(raw)
    answer = _explicit_answer_text(scenario)
    if answer is None and number is None:
        # A binary outcome is not an answer string; deriving "up"/"down" and
        # substring-matching it against prose would flag the word "update".
        return None
    for index, entry in enumerate(scenario.evidence):
        text = _normalized(entry.text)
        if number is not None:
            if _number_in(text, number):
                return f"evidence[{index}]"
        elif answer is not None and answer in text:
            return f"evidence[{index}]"
    return None


def _answer_in_question(scenario: Scenario) -> bool:
    before_question_mark = _normalized(scenario.question.split("?", 1)[0])
    word = _answer_word(scenario)
    if word is not None and _contains_word(before_question_mark, word):
        return True
    number = _numeric_answer(scenario)
    return number is not None and _number_in(before_question_mark, number)


def _post_as_of_import(scenario: Scenario) -> Optional[str]:
    for index, entry in enumerate(scenario.evidence):
        if entry.observed_at is not None and entry.observed_at > scenario.as_of:
            return f"evidence[{index}].observed_at"
    return None


def _metric(scenario: Scenario) -> Optional[str]:
    value = scenario.metric or scenario.resolution.get("metric")
    if isinstance(value, str) and value.strip():
        return _normalized(value)
    return None


def _answer_signature(scenario: Scenario) -> Optional[str]:
    # Numeric answers are compared as exact decimal text ("0.5" == "0.50"),
    # because a number and its padded spelling are the same answer; everything
    # else stays a normalized string, so a word never equals a number. The
    # prefixes keep a number and the text of that number from cross-comparing.
    #
    # "up" and "down" stay unprefixed: ``_answer_word()`` derives exactly those
    # two words from the outcome, so an explicit ``answer="up"`` and a scenario
    # that states only ``outcome=1`` are stating the same answer. Prefixing the
    # explicit one would split one answer across two namespaces and report a
    # clean pack as contaminated. A numeric answer is still ``num:``-prefixed
    # against that word, because a number and a word are never the same answer
    # (#309 AC3) — ``answer=1`` beside an outcome-only ``up`` is a real
    # conflict, and ``test_numeric_answer_conflicts_with_the_outcome_word``
    # pins it as intended rather than as noise.
    number = _numeric_answer(scenario)
    if number is not None:
        return f"num:{number}"
    answer = _explicit_answer_text(scenario)
    if answer in {"up", "down"}:
        return answer
    if answer is not None:
        return f"text:{answer}"
    return _answer_word(scenario)


def _overlapping_conflicts(bench: BeliefBench) -> list[ContaminationHit]:
    hits: list[ContaminationHit] = []
    groups: dict[tuple[str, str], list[Scenario]] = {}
    for scenario in bench.scenarios:
        metric = _metric(scenario)
        if metric is not None:
            groups.setdefault((scenario.entity_id, metric), []).append(scenario)
    for group in groups.values():
        for index, first in enumerate(group):
            for second in group[index + 1 :]:
                # Half-open windows [as_of, resolved_at): touching endpoints do
                # not overlap.
                if not (
                    first.as_of < second.resolved_at
                    and second.as_of < first.resolved_at
                ):
                    continue
                left = _answer_signature(first)
                right = _answer_signature(second)
                if left is None or right is None or left == right:
                    continue
                hits.append(
                    ContaminationHit(
                        first.id,
                        OVERLAPPING_CONFLICT,
                        f"resolution_window:{second.id}",
                    )
                )
                hits.append(
                    ContaminationHit(
                        second.id,
                        OVERLAPPING_CONFLICT,
                        f"resolution_window:{first.id}",
                    )
                )
    return hits


def holdout_overlap(bench: BeliefBench, other: BeliefBench) -> list[ContaminationHit]:
    """Questions that sit in both packs, one hit per colliding pair.

    The key is the one the pack rule already uses for duplicates — ``entity_id``,
    ``as_of`` and the normalized question — so whitespace or case cannot hide a
    leak. ``field`` names both scenario ids: a reader has to be able to find the
    pair without holding either pack open.
    """

    seen: dict[tuple[str, datetime, str], str] = {}
    for scenario in other.scenarios:
        seen.setdefault(
            (
                scenario.entity_id,
                scenario.as_of,
                _normalized_question(scenario.question),
            ),
            scenario.id,
        )
    hits: list[ContaminationHit] = []
    for scenario in bench.scenarios:
        key = (
            scenario.entity_id,
            scenario.as_of,
            _normalized_question(scenario.question),
        )
        counterpart = seen.get(key)
        if counterpart is None:
            continue
        hits.append(
            ContaminationHit(
                scenario.id,
                HOLDOUT_OVERLAP,
                f"overlap:{scenario.id}<->{counterpart}",
            )
        )
    return hits


def contamination_report(
    bench: BeliefBench, *, holdout: BeliefBench | None = None
) -> list[ContaminationHit]:
    """Every structural contamination hit, sorted and order-independent.

    ``holdout`` is the opposite side of the split: when it is given, a question
    present in both packs is reported as ``holdout-overlap``. The single-pack
    conditions are unchanged, and their order in the result is stable.
    """

    hits: list[ContaminationHit] = []
    for scenario in bench.scenarios:
        field = _answer_in_evidence(scenario)
        if field is not None:
            hits.append(ContaminationHit(scenario.id, ANSWER_IN_EVIDENCE, field))
        if _answer_in_question(scenario):
            hits.append(ContaminationHit(scenario.id, ANSWER_IN_QUESTION, "question"))
        field = _post_as_of_import(scenario)
        if field is not None:
            hits.append(ContaminationHit(scenario.id, POST_AS_OF_IMPORT, field))
    hits.extend(_overlapping_conflicts(bench))
    if holdout is not None:
        hits.extend(holdout_overlap(bench, holdout))
    return sorted(hits, key=lambda hit: (hit.scenario_id, hit.condition, hit.field))


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def pack_sha256(path: str | Path) -> str:
    """SHA-256 over the pack file bytes, not the parsed structure."""

    return _sha256(Path(path).read_bytes())


def _module_sha256(name: str) -> str:
    return _sha256(Path(__file__).with_name(name).read_bytes())


def holdout_digest_path(pack_path: str | Path) -> Path:
    """The pinned digest file beside a holdout pack."""

    return Path(pack_path).parent / HOLDOUT_DIGEST_FILENAME


def _digest_entries(text: str) -> list[tuple[str, str | None]]:
    entries: list[tuple[str, str | None]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        entries.append((parts[0], parts[1].strip() if len(parts) > 1 else None))
    return entries


def pinned_holdout_digest(pack_path: str | Path) -> str:
    """The sha256 the digest file pins for this pack.

    One line per pack, ``<sha256>  <filename>``, so a second holdout pack is one
    more line. A single bare digest line is accepted for the one-pack case.
    """

    target = Path(pack_path)
    digest_path = holdout_digest_path(target)
    try:
        text = digest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BeliefBenchPackError(
            f"missing {HOLDOUT_DIGEST_FILENAME} beside {target}: {digest_path}"
        ) from exc
    entries = _digest_entries(text)
    if not entries:
        raise BeliefBenchPackError(f"{digest_path} pins no digest")
    if len(entries) == 1 and entries[0][1] is None:
        return entries[0][0]
    for digest, name in entries:
        if name == target.name:
            return digest
    raise BeliefBenchPackError(
        f"{digest_path} pins no digest for {target.name}"
    )


def verify_holdout_digest(pack_path: str | Path) -> str:
    """Return a holdout pack's sha256 after it matches the pinned line.

    This is the lock: reading a holdout is allowed, changing it silently is not.
    An edit that is not followed by an updated ``HOLDOUT.sha256`` line fails
    here, before any baseline runs.
    """

    target = Path(pack_path)
    pinned = pinned_holdout_digest(target)
    actual = pack_sha256(target)
    if actual != pinned:
        raise BeliefBenchPackError(
            f"holdout digest mismatch for {target}: "
            f"pinned {pinned}, file has {actual}"
        )
    return actual


def build_manifest(
    pack_path: str | Path,
    bench: BeliefBench,
    *,
    command: str,
    snapshot: dict[str, str] | None = None,
    holdout_digest_verified: bool = False,
) -> dict[str, Any]:
    """The record that makes a published score reproducible byte-for-byte.

    ``snapshot`` is the verified archive lineage when the run was pinned to one:
    ``snapshot_path``, ``snapshot_hash`` and ``as_of``, all from the single
    verification read. It belongs in the manifest and not only on stdout — a
    record that cannot name the archive it scored leaves the replay guarantee
    unexecutable from the artifact, which is the one thing this file exists for.

    ``version`` and ``split`` come from the pack itself, and
    ``holdout_digest_verified`` is true only when the run read a holdout pack
    after its digest matched — a dev run records ``false`` because it never
    opens the holdout file at all. ``subset_rule`` names the rule that actually
    applied: a dev pack records the coverage rule, a holdout pack records the
    exemption instead of a rule it never ran.
    """

    if not command.strip():
        raise ValueError("command must be a non-empty string")
    manifest: dict[str, Any] = {
        "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
        "pack": str(pack_path),
        "pack_id": bench.pack_id,
        "pack_sha256": pack_sha256(pack_path),
        "pack_version": bench.version,
        "split": bench.split,
        "holdout_digest_verified": bool(holdout_digest_verified),
        "scenario_count": len(bench),
        "scenario_ids": sorted(scenario.id for scenario in bench.scenarios),
        "subset_rule": HOLDOUT_SUBSET_RULE if bench.split == "holdout" else SUBSET_RULE,
        "harness": {
            "cli_version": __version__,
            "beliefbench_sha256": _module_sha256("beliefbench.py"),
            "baselines_sha256": _module_sha256("baselines.py"),
        },
        "command": command,
    }
    if snapshot is not None:
        manifest["snapshot"] = {
            "snapshot_path": str(snapshot["snapshot_path"]),
            "snapshot_hash": snapshot["snapshot_hash"],
            "as_of": snapshot["as_of"],
        }
    return manifest


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")


def write_manifest(path: str | Path, manifest: dict[str, Any]) -> bool:
    """Write the manifest; return ``True`` when a previous record differed."""

    target = Path(path)
    body = manifest_bytes(manifest)
    previous = target.read_bytes() if target.exists() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    return previous is not None and previous != body


def load_pack(
    path: str | Path,
    *,
    enforce_coverage: bool = True,
    allow_holdout: bool = False,
    enforce_contamination: bool = True,
    allow_external: bool = False,
) -> BeliefBench:
    """Load a scenario pack, refusing one that breaks the coverage rule.

    ``enforce_coverage=False`` exists for contamination tests and tools that
    validate a deliberate slice; it never skips the contamination rule.

    ``allow_holdout`` is the only way to read a pack whose ``split`` is
    ``holdout``. A caller that wants to report contamination instead of refusing
    it passes ``enforce_contamination=False``; the run is then responsible for
    printing the hits and failing where it promised to. A holdout pack is exempt
    from the coverage rule only; the duplicate-key rule and the per-scenario
    checks apply to both splits.

    ``allow_external`` is the operator-supplied path: a real-data pack built
    from licensed data is not committed and cannot claim ``in-repo`` provenance,
    so a registry verifier may admit a named non-empty ``provenance.authored``
    value. The default stays refuse-by-default, and no pack content is fetched
    or redistributed by this flag.
    """

    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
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

    version = payload.get("version")
    if not isinstance(version, str) or not version.strip():
        raise BeliefBenchPackError(
            f"pack {pack_id} has no version field; a score must name the pack "
            "version it was measured on, so a pack without one is refused "
            "rather than given a default"
        )

    split = payload.get("split", DEFAULT_SPLIT)
    if split not in SPLITS:
        raise BeliefBenchPackError(
            f"pack {pack_id} split is {split!r}; "
            f"split must be one of {', '.join(SPLITS)}"
        )
    if split == "holdout" and not allow_holdout:
        raise BeliefBenchPackError(
            f"holdout pack requires --allow-holdout: pack {pack_id} "
            f"({target}) is split holdout"
        )

    provenance = payload.get("provenance")
    if not isinstance(provenance, dict) or not provenance.get("authored"):
        raise BeliefBenchPackError(f"pack {pack_id} has no provenance.authored field")
    if provenance["authored"] != "in-repo":
        if not allow_external:
            raise BeliefBenchPackError(
                f"pack {pack_id} provenance is {provenance['authored']!r}; "
                "only in-repo authored scenarios are admitted unless "
                "allow_external is set for an operator-supplied real-data pack"
            )

    items = payload.get("scenarios")
    if not isinstance(items, list) or not items:
        raise BeliefBenchPackError(f"pack {pack_id} has no scenarios")

    bench = BeliefBench(
        pack_id=pack_id,
        provenance=dict(provenance),
        version=version,
        split=split,
    )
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

    # The coverage rule measures the corpus a score is published against. A
    # holdout is deliberately a hidden sample, so it is exempt from that rule —
    # but never from the duplicate rule or the per-scenario and contamination
    # rules below, which is why the duplicate check is called outside the block.
    if enforce_coverage and split != "holdout":
        _check_coverage(bench)
    _check_duplicate_keys(bench)
    report = contamination_report(bench)
    if report and enforce_contamination:
        pack_label = bench.pack_id or "<unnamed pack>"
        detail = "; ".join(
            f"{hit.scenario_id} {hit.condition} {hit.field}" for hit in report
        )
        raise BeliefBenchPackError(
            f"pack {pack_label} is contaminated ({len(report)} hits): {detail}"
        )
    return bench
