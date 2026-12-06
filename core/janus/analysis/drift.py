"""Deterministic feature drift signals and the SLO gate.

The module is deliberately pure: it reads rows and a policy and returns a
verdict. It never opens the store, never schedules itself, and never promotes a
feature version — those are separate concerns.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

MIN_BASELINE_VALUES = 10
METRIC_ORDER = ("psi", "ks", "coverage", "age_hours")
ROW_COLUMNS = ("feature", "version", "entity_id", "as_of", "value")
POLICY_KEYS = ("psi_max", "ks_max", "coverage_min", "max_age_hours", "universe_size")


class DriftInputError(ValueError):
    """Invalid input the caller must fix (CLI exit 2)."""


class DriftPolicyError(DriftInputError):
    """An invalid policy file (CLI exit 2)."""


class DriftDataError(ValueError):
    """Insufficient data for a verdict (CLI exit 3)."""


def _as_float_array(values: Iterable[Any], what: str) -> np.ndarray:
    array = np.asarray(list(values), dtype=float)
    if array.size == 0:
        raise DriftInputError(f"invalid input — {what} window is empty")
    if not np.isfinite(array).all():
        raise DriftInputError(f"invalid input — {what} window has a non-finite value")
    return array


def psi_bin_counts(
    reference: Iterable[float],
    current: Iterable[float],
    *,
    bins: int = 5,
) -> tuple[list[int], list[int]]:
    """Counts per right-closed reference-quantile bin, for the record.

    Exposed so the bin convention is observable instead of implied: a test can
    pin the edges and the counts a later refactor must preserve.
    """

    if bins < 2:
        raise DriftInputError("invalid input — psi needs at least two bins")
    ref = _as_float_array(reference, "psi reference")
    cur = _as_float_array(current, "psi current")
    edges = np.quantile(ref, [k / bins for k in range(1, bins)])
    ref_counts = np.bincount(np.searchsorted(edges, ref, side="left"), minlength=bins)
    cur_counts = np.bincount(np.searchsorted(edges, cur, side="left"), minlength=bins)
    return ref_counts.tolist(), cur_counts.tolist()


def psi(
    reference: Iterable[float],
    current: Iterable[float],
    *,
    bins: int = 5,
    epsilon: float = 1e-6,
) -> float:
    """Population Stability Index with reference-quantile bin edges.

    Edges are the reference window's quantiles at ``k / bins`` for
    ``k = 1..bins-1`` and bins are right-closed: ``(-inf, e1]``, ``(e1, e2]``,
    ..., ``(e_last, +inf)``. Shares are clamped up to ``epsilon`` before the
    sum so an empty bin yields a finite, documented number rather than ``inf``.
    """

    if not math.isfinite(epsilon) or epsilon <= 0.0:
        raise DriftInputError("invalid input — psi epsilon must be positive")
    ref = _as_float_array(reference, "psi reference")
    cur = _as_float_array(current, "psi current")
    ref_counts, cur_counts = psi_bin_counts(ref, cur, bins=bins)
    ref_share = np.maximum(np.asarray(ref_counts, dtype=float) / ref.size, epsilon)
    cur_share = np.maximum(np.asarray(cur_counts, dtype=float) / cur.size, epsilon)
    return float(np.sum((cur_share - ref_share) * np.log(cur_share / ref_share)))


def ks(reference: Iterable[float], current: Iterable[float]) -> float:
    """Two-sample Kolmogorov–Smirnov statistic on the empirical CDFs.

    No p-value and no critical-value table: the policy supplies thresholds.
    """

    ref = np.sort(_as_float_array(reference, "ks reference"))
    cur = np.sort(_as_float_array(current, "ks current"))
    points = np.unique(np.concatenate([ref, cur]))
    ref_cdf = np.searchsorted(ref, points, side="right") / ref.size
    cur_cdf = np.searchsorted(cur, points, side="right") / cur.size
    return float(np.max(np.abs(ref_cdf - cur_cdf)))


def coverage(entities: Iterable[str], universe_size: int) -> float:
    """Share of the declared universe that carries a value in the window."""

    if isinstance(universe_size, bool) or not isinstance(universe_size, int):
        raise DriftInputError("invalid input — universe_size must be an integer")
    if universe_size <= 0:
        raise DriftInputError("invalid input — universe_size must be positive")
    present = {str(entity) for entity in entities}
    if len(present) > universe_size:
        raise DriftInputError(
            f"invalid input — {len(present)} entities exceed universe_size {universe_size}"
        )
    return len(present) / universe_size


def freshness_hours(latest_as_of: datetime, as_of: datetime) -> float:
    """Hours between the latest materialization and the reporting clock."""

    for stamp, label in ((latest_as_of, "latest_as_of"), (as_of, "as_of")):
        if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
            raise DriftInputError(f"invalid input — {label} must be timezone-aware")
    delta = as_of - latest_as_of
    if delta.total_seconds() < 0:
        raise DriftInputError(
            f"invalid input — negative age: latest {iso_z(latest_as_of)} "
            f"is after as_of {iso_z(as_of)}"
        )
    return delta.total_seconds() / 3600.0


def iso_z(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class DriftRow:
    feature: str
    version: str
    entity_id: str
    as_of: datetime
    value: float


@dataclass(frozen=True)
class DriftPolicy:
    psi_max: float
    ks_max: float
    coverage_min: float
    max_age_hours: float
    universe_size: int

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "DriftPolicy":
        if not isinstance(payload, Mapping):
            raise DriftPolicyError("invalid policy — expected a JSON object")
        unknown = sorted(set(payload) - set(POLICY_KEYS))
        if unknown:
            raise DriftPolicyError(f"invalid policy — unknown key {unknown[0]}")
        for key in POLICY_KEYS:
            if key not in payload:
                raise DriftPolicyError(f"invalid policy — {key} missing")

        def number(key: str) -> float:
            value = payload[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise DriftPolicyError(f"invalid policy — {key} must be a number")
            if not math.isfinite(float(value)):
                raise DriftPolicyError(f"invalid policy — {key} must be finite")
            return float(value)

        psi_max = number("psi_max")
        ks_max = number("ks_max")
        coverage_min = number("coverage_min")
        max_age_hours = number("max_age_hours")
        universe = payload["universe_size"]
        if isinstance(universe, bool) or not isinstance(universe, int):
            raise DriftPolicyError("invalid policy — universe_size must be a positive integer")
        if psi_max < 0.0:
            raise DriftPolicyError("invalid policy — psi_max must be >= 0")
        if ks_max < 0.0:
            raise DriftPolicyError("invalid policy — ks_max must be >= 0")
        if not 0.0 <= coverage_min <= 1.0:
            raise DriftPolicyError("invalid policy — coverage_min must be between 0 and 1")
        if max_age_hours < 0.0:
            raise DriftPolicyError("invalid policy — max_age_hours must be >= 0")
        if universe <= 0:
            raise DriftPolicyError("invalid policy — universe_size must be a positive integer")
        return cls(
            psi_max=psi_max,
            ks_max=ks_max,
            coverage_min=coverage_min,
            max_age_hours=max_age_hours,
            universe_size=universe,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "psi_max": self.psi_max,
            "ks_max": self.ks_max,
            "coverage_min": self.coverage_min,
            "max_age_hours": self.max_age_hours,
            "universe_size": self.universe_size,
        }


def load_policy(path: Any) -> tuple[DriftPolicy, str]:
    """Read and hash a policy file. The hash is over the file bytes."""

    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise DriftPolicyError(f"invalid policy — cannot read {path}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DriftPolicyError(f"invalid policy — not valid JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise DriftPolicyError("invalid policy — expected a JSON object")
    policy = DriftPolicy.from_dict(payload)
    return policy, hashlib.sha256(raw).hexdigest()


def load_rows_csv(path: Any) -> list[DriftRow]:
    """Load ``feature,version,entity_id,as_of,value`` rows."""

    try:
        with open(path, newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            fieldnames = reader.fieldnames or []
            missing = [column for column in ROW_COLUMNS if column not in fieldnames]
            if missing:
                raise DriftInputError("invalid input — missing column(s): " + ", ".join(missing))
            rows: list[DriftRow] = []
            for number, record in enumerate(reader, start=2):
                rows.append(_parse_row(record, number))
    except OSError as exc:
        raise DriftInputError(f"invalid input — cannot read {path}: {exc}") from exc
    if not rows:
        raise DriftDataError(f"insufficient data — no rows in {path}")
    return rows


def _parse_row(record: Mapping[str, str], line: int) -> DriftRow:
    try:
        stamp = _parse_stamp(record["as_of"])
    except (TypeError, ValueError) as exc:
        raise DriftInputError(f"invalid input — row {line}: bad as_of") from exc
    if stamp.tzinfo is None or stamp.tzinfo.utcoffset(stamp) is None:
        raise DriftInputError(f"invalid input — row {line}: as_of must be timezone-aware")
    try:
        value = float(record["value"])
    except (TypeError, ValueError) as exc:
        raise DriftInputError(f"invalid input — row {line}: bad value") from exc
    if not math.isfinite(value):
        raise DriftInputError(f"invalid input — row {line}: value must be finite")
    return DriftRow(
        feature=(record["feature"] or "").strip(),
        version=(record["version"] or "").strip(),
        entity_id=(record["entity_id"] or "").strip(),
        as_of=stamp.astimezone(timezone.utc),
        value=value,
    )


def _parse_stamp(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


@dataclass(frozen=True)
class MetricResult:
    name: str
    value: float
    threshold: float
    breached: bool
    comparison: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "threshold": self.threshold,
            "breached": self.breached,
            "comparison": self.comparison,
        }


@dataclass(frozen=True)
class FeatureSlo:
    feature: str
    version: str
    baseline_as_of: datetime
    current_as_of: datetime
    baseline_count: int
    current_count: int
    metrics: tuple[MetricResult, ...]

    @property
    def breached(self) -> bool:
        return any(metric.breached for metric in self.metrics)

    @property
    def breached_names(self) -> tuple[str, ...]:
        return tuple(metric.name for metric in self.metrics if metric.breached)

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "version": self.version,
            "breached": self.breached,
            "baseline": {
                "as_of": iso_z(self.baseline_as_of),
                "count": self.baseline_count,
            },
            "current": {
                "as_of": iso_z(self.current_as_of),
                "count": self.current_count,
            },
            "metrics": [metric.to_dict() for metric in self.metrics],
        }


@dataclass(frozen=True)
class SloReport:
    as_of: datetime
    pairs: tuple[FeatureSlo, ...]

    @property
    def breached(self) -> bool:
        return any(pair.breached for pair in self.pairs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": iso_z(self.as_of),
            "breached": self.breached,
            "pairs": [pair.to_dict() for pair in self.pairs],
            "drift_hash": drift_hash(self),
        }


def drift_hash(report: SloReport) -> str:
    """Hash the sorted ``(feature, version, metric, value)`` tuples.

    The payload is built in sorted order, so the fingerprint of a report
    depends only on its content, not on the order the pairs and metrics were
    collected in.
    """

    payload = sorted(
        (
            pair.feature,
            pair.version,
            tuple(
                sorted(
                    ((metric.name, metric.value) for metric in pair.metrics),
                    key=lambda metric: (metric[0], metric[1]),
                )
            ),
        )
        for pair in report.pairs
    )
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _unique_entities(
    rows: Sequence[tuple[str, float]], feature: str, version: str, stamp: datetime
) -> dict[str, float]:
    seen: dict[str, float] = {}
    for entity, value in rows:
        if entity in seen:
            raise DriftInputError(
                f"invalid input — duplicate entity {entity} in {feature} "
                f"{version} window {iso_z(stamp)}"
            )
        seen[entity] = value
    return seen


def evaluate(
    rows: Sequence[DriftRow],
    policy: DriftPolicy,
    *,
    as_of: datetime,
) -> SloReport:
    """Compare the latest window against the earliest baseline per pair."""

    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise DriftInputError("as_of must be timezone-aware")
    clock = as_of.astimezone(timezone.utc)

    windows: dict[tuple[str, str], dict[datetime, list[tuple[str, float]]]] = {}
    for row in rows:
        key = (row.feature, row.version)
        windows.setdefault(key, {}).setdefault(row.as_of, []).append((row.entity_id, row.value))

    pairs: list[FeatureSlo] = []
    for feature, version in windows:
        stamps = sorted(windows[(feature, version)])
        if len(stamps) < 2:
            raise DriftDataError(f"insufficient data — no baseline rows for {feature} {version}")
        baseline_stamp = stamps[0]
        current_candidates = [
            stamp for stamp in stamps if stamp > baseline_stamp and stamp <= clock
        ]
        if not current_candidates:
            raise DriftDataError(
                f"insufficient data — no current window for {feature} {version} "
                f"at or before {iso_z(clock)}"
            )
        current_stamp = current_candidates[-1]

        baseline = _unique_entities(
            windows[(feature, version)][baseline_stamp], feature, version, baseline_stamp
        )
        current = _unique_entities(
            windows[(feature, version)][current_stamp], feature, version, current_stamp
        )
        if len(baseline) < MIN_BASELINE_VALUES:
            raise DriftDataError(
                f"insufficient data — baseline for {feature} {version} has "
                f"{len(baseline)} values, needs {MIN_BASELINE_VALUES}"
            )

        baseline_values = [baseline[entity] for entity in sorted(baseline)]
        current_values = [current[entity] for entity in sorted(current)]
        psi_value = psi(baseline_values, current_values)
        ks_value = ks(baseline_values, current_values)
        coverage_value = coverage(current.keys(), policy.universe_size)
        try:
            age_value = freshness_hours(current_stamp, clock)
        except DriftInputError as exc:
            raise DriftInputError(
                f"invalid input — negative age for {feature} {version}: "
                f"latest {iso_z(current_stamp)} is after as_of {iso_z(clock)}"
            ) from exc

        metrics = (
            MetricResult("psi", psi_value, policy.psi_max, psi_value > policy.psi_max, ">"),
            MetricResult("ks", ks_value, policy.ks_max, ks_value > policy.ks_max, ">"),
            MetricResult(
                "coverage",
                coverage_value,
                policy.coverage_min,
                coverage_value < policy.coverage_min,
                "<",
            ),
            MetricResult(
                "age_hours",
                age_value,
                policy.max_age_hours,
                age_value > policy.max_age_hours,
                ">",
            ),
        )
        pairs.append(
            FeatureSlo(
                feature=feature,
                version=version,
                baseline_as_of=baseline_stamp,
                current_as_of=current_stamp,
                baseline_count=len(baseline),
                current_count=len(current),
                metrics=metrics,
            )
        )

    pairs.sort(key=lambda pair: (not pair.breached, pair.feature, pair.version))
    return SloReport(as_of=clock, pairs=tuple(pairs))


def blocked_lines(report: SloReport) -> list[str]:
    """Render the ``promotion blocked`` line for each breached pair."""

    lines: list[str] = []
    for pair in report.pairs:
        if not pair.breached:
            continue
        parts = [
            f"{metric.name} {metric.value:.6f} {metric.comparison} {metric.threshold:.6f}"
            for metric in pair.metrics
            if metric.breached
        ]
        lines.append(
            f"promotion blocked — {pair.feature} {pair.version} (" + "; ".join(parts) + ")"
        )
    return lines


def metric_line(pair: FeatureSlo) -> str:
    parts = [
        f"{metric.name} {metric.value:.6f} {metric.threshold:.6f} "
        f"{'BREACH' if metric.breached else 'ok'}"
        for metric in pair.metrics
    ]
    return f"{pair.feature} {pair.version} " + " ".join(parts)
