from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from ..memory.store import JanusStore
from .counterfactual import CounterfactualLeak, CounterfactualReplay, ReplaySide

#: Metrics whose "up" direction is the raw sign of the delta. A metric that is
#: better when it falls (for example a drawdown) registers ``-1`` here and its
#: direction flips without touching the rows.
METRIC_POLARITY: dict[str, int] = {"probability": 1, "evidence_count": 1}

#: Deltas at or below this size read as "flat" instead of a rounding artefact.
FLAT_EPSILON = 1e-12

_METRIC_ORDER = ("probability", "evidence_count")


@dataclass(frozen=True, init=False)
class Variant:
    """One counterfactual configuration to replay against the baseline.

    ``evidence_ids`` are evidence ids to exclude from the recorded as-of set;
    ``persona_id`` swaps the scoring persona; ``feature_overrides`` pins feature
    values on the replayed side. Names are unique within a batch.
    """

    name: str
    evidence_ids: tuple[str, ...] = ()
    persona_id: Optional[str] = None
    feature_overrides: Mapping[str, float] = field(default_factory=dict)

    def __init__(
        self,
        name: str,
        *,
        evidence_ids: Optional[Sequence[str]] = None,
        persona_id: Optional[str] = None,
        feature_overrides: Optional[Mapping[str, float]] = None,
    ) -> None:
        object.__setattr__(self, "name", name)
        object.__setattr__(
            self,
            "evidence_ids",
            tuple(sorted({str(value) for value in (evidence_ids or ())})),
        )
        object.__setattr__(self, "persona_id", persona_id)
        object.__setattr__(
            self,
            "feature_overrides",
            dict(
                sorted(
                    (str(key), float(value))
                    for key, value in (feature_overrides or {}).items()
                )
            ),
        )


@dataclass(frozen=True)
class BatchRow:
    """One metric of one variant against the baseline side."""

    variant: Variant
    metric: str
    baseline_value: float | int
    variant_value: float | int
    delta: float
    direction: str
    citations: tuple[str, ...]


@dataclass(frozen=True)
class SkippedVariant:
    """A variant that could not be scored, with the reason it was skipped."""

    variant: str
    reason: str


@dataclass(frozen=True)
class BatchReport:
    rows: tuple[BatchRow, ...]
    baseline_ref: str
    skipped: tuple[SkippedVariant, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows": [asdict(row) for row in self.rows],
            "baseline_ref": self.baseline_ref,
            "skipped": [asdict(entry) for entry in self.skipped],
        }


def _require_aware(as_of: datetime) -> None:
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")


def _baseline_ref(prediction_id: str, as_of: datetime, baseline: ReplaySide) -> str:
    payload = json.dumps(
        {
            "probability": baseline.probability,
            "features": baseline.features,
            "evidence_ids": list(baseline.evidence_ids),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return f"baseline:{prediction_id}@{as_of.isoformat()}#{digest}"


def _direction(metric: str, delta: float) -> str:
    polarity = METRIC_POLARITY.get(metric, 1)
    if abs(delta) <= FLAT_EPSILON:
        return "flat"
    return "up" if delta * polarity > 0 else "down"


def _metric_order(metric: str) -> tuple[int, str]:
    if metric in _METRIC_ORDER:
        return (_METRIC_ORDER.index(metric), "")
    return (len(_METRIC_ORDER), metric)


def run_batch(
    store: JanusStore,
    *,
    prediction_id: str,
    baseline: Optional[ReplaySide],
    variants: Sequence[Variant],
    as_of: datetime,
) -> BatchReport:
    """Replay ``variants`` of one prediction and diff each against ``baseline``.

    Every row cites ``baseline_ref`` plus the evidence ids of the replayed side,
    so a diff can be traced back to the recorded decision without re-running
    anything. Evidence published after ``as_of`` is excluded from every replay,
    which makes an earlier ``as_of`` a strictly narrower view of the same
    prediction.

    Limitations: the truncation window is applied on top of the recorded
    prediction's as-of set, so evidence that was already expired at the
    prediction as-of cannot be resurrected by an earlier ``as_of``. The batch is
    read-only, adds no metric beyond the fields of ``CounterfactualReport``, and
    has no execution path. Operational cost is one replay per variant over the
    prediction's as-of evidence, in memory, with no network calls.
    """

    if baseline is None:
        raise ValueError("baseline is required")
    if not variants:
        raise ValueError("at least one variant is required")
    names = [variant.name for variant in variants]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"duplicate variant name {duplicates[0]!r}")
    _require_aware(as_of)

    prediction = store.get_prediction(prediction_id)
    if prediction is None:
        raise KeyError(f"unknown prediction: {prediction_id}")
    thesis = store.get_thesis(prediction.thesis_id)
    if thesis is None:
        raise KeyError(f"unknown thesis: {prediction.thesis_id}")

    recorded = store.query_observations_as_of(
        thesis.entity_id, prediction.as_of, mode="published"
    )
    known = {observation.id: observation for observation in recorded}
    for variant in variants:
        for evidence_id in variant.evidence_ids:
            if evidence_id not in known:
                raise CounterfactualLeak(
                    f"evidence {evidence_id!r} is not in the as_of evidence set"
                )
    after_as_of = {
        observation.id
        for observation in recorded
        if observation.published_at > as_of
    }

    skipped: list[SkippedVariant] = []
    runnable: list[Variant] = []
    for variant in variants:
        unknown = sorted(
            key for key in variant.feature_overrides if key not in baseline.features
        )
        if unknown:
            skipped.append(
                SkippedVariant(
                    variant=variant.name,
                    reason="unknown feature override: "
                    + ", ".join(repr(key) for key in unknown),
                )
            )
        else:
            runnable.append(variant)

    baseline_ref = _baseline_ref(prediction_id, as_of, baseline)
    replay = CounterfactualReplay(store)
    rows: list[BatchRow] = []
    for variant in runnable:
        report = replay.replay(
            prediction_id,
            remove_evidence=tuple(sorted(set(variant.evidence_ids) | after_as_of)),
            persona_id=variant.persona_id,
            feature_overrides=dict(variant.feature_overrides),
        )
        side = report.counterfactual
        citations = (baseline_ref, *sorted(side.evidence_ids))
        metrics: list[tuple[str, float | int, float | int]] = [
            ("probability", baseline.probability, side.probability),
            ("evidence_count", len(baseline.evidence_ids), len(side.evidence_ids)),
        ]
        for key in sorted(variant.feature_overrides):
            metrics.append(
                (
                    f"feature:{key}",
                    baseline.features[key],
                    side.features[key],
                )
            )
        for metric, baseline_value, variant_value in metrics:
            delta = float(variant_value) - float(baseline_value)
            rows.append(
                BatchRow(
                    variant=variant,
                    metric=metric,
                    baseline_value=baseline_value,
                    variant_value=variant_value,
                    delta=delta,
                    direction=_direction(metric, delta),
                    citations=citations,
                )
            )

    rows.sort(key=lambda row: (row.variant.name, _metric_order(row.metric)))
    skipped.sort(key=lambda entry: entry.variant)
    return BatchReport(
        rows=tuple(rows), baseline_ref=baseline_ref, skipped=tuple(skipped)
    )
