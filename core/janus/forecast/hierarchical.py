"""Partial-pooling hierarchical direction model (JAN-118).

A logistic likelihood over ``rsi_14``/``trend``/``breadth`` with Gaussian priors
on entity, sector and regime offsets, fitted by MAP + Newton and reported with
the Laplace approximation. Pure numpy: no sampler, no RNG, no new dependency,
no store, no network.

Two properties are the point of the card, and tests enforce them rather than
prose: a thin group gets a visibly wider interval than a thick one, and an
outcome that resolved after ``as_of`` cannot move the estimate. Rows are sorted
before any statistic and the artifact is canonical JSON, so two runs on the same
input are byte-identical and a shuffled dataset hashes the same.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import numpy as np

FEATURES = ("rsi_14", "trend", "breadth")
LEVELS = ("entity", "sector", "regime")
CI90_Z = 1.6448536269514722
ARTIFACT_VERSION = 1
RESOLUTION_DAYS = 30
GLOBAL_PRIOR_SD = 100.0
GLOBAL_PRIOR_PRECISION = 1.0 / GLOBAL_PRIOR_SD**2
DEFAULT_TAU = 1.0
NEWTON_MAX_ITERATIONS = 200
NEWTON_TOLERANCE = 1e-10
ROUND_DECIMALS = 12
REPLAY_TOLERANCE = 1e-12
LIMITATIONS = (
    "synthetic fixture only: no predictive-skill claim, no transaction costs, "
    "no per-horizon pooling, tau is fixed rather than learned"
)


class HierarchicalError(Exception):
    """A failure the CLI maps to a non-zero exit code."""

    exit_code = 3


class HierarchicalUsageError(HierarchicalError):
    """Bad input: exit 2, nothing was fitted."""

    exit_code = 2


class HierarchicalDataError(HierarchicalError):
    """Not enough usable data: exit 3."""

    exit_code = 3


class HierarchicalNumericalError(HierarchicalError):
    """The arithmetic did not produce a probability: exit 4."""

    exit_code = 4


@dataclass(frozen=True)
class TrainingRow:
    as_of: date
    entity: str
    sector: str
    regime: str
    features: tuple[float, float, float]
    outcome: float

    @property
    def resolved_at(self) -> date:
        """When the outcome existed: a fixture convention, not a product rule."""

        return self.as_of + timedelta(days=RESOLUTION_DAYS)


@dataclass(frozen=True)
class FittedModel:
    """A fitted model or a loaded artifact; both predict the same way."""

    levels: dict[str, tuple[str, ...]]
    mean: tuple[float, ...]
    std: tuple[float, ...]
    theta: np.ndarray
    cov: np.ndarray
    card: dict[str, Any]
    n_training: int

    def predict(self, probe: dict[str, Any]) -> dict[str, Any]:
        return _predict_one(self, probe)


def _sigmoid(value: float) -> float:
    clipped = min(50.0, max(-50.0, value))
    return 1.0 / (1.0 + math.exp(-clipped))


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _round(value: float) -> float:
    rounded = round(float(value), ROUND_DECIMALS)
    return 0.0 if rounded == 0.0 else rounded


def _round_all(payload: Any) -> Any:
    if isinstance(payload, float):
        return _round(payload)
    if isinstance(payload, dict):
        return {key: _round_all(value) for key, value in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [_round_all(value) for value in payload]
    return payload


def _iso(stamp: date) -> str:
    return f"{stamp.isoformat()}T00:00:00Z"


def utc_date(stamp: datetime) -> date:
    """The UTC calendar day an ``as_of`` stamp names."""

    if stamp.tzinfo is None:
        raise HierarchicalUsageError("hierarchical: as_of must include a timezone offset")
    return stamp.astimezone(timezone.utc).date()


def ensure_not_future(stamp: datetime, *, now: datetime | None = None) -> None:
    """Refuse a future ``as_of``, matching the ledger's own refusal."""

    current = now or datetime.now(timezone.utc)
    if stamp > current:
        rendered = stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        raise HierarchicalUsageError(f"hierarchical: as_of {rendered} is in the future")


def validate_tau(tau: float) -> float:
    if not math.isfinite(tau) or tau < 0.0:
        raise HierarchicalUsageError("hierarchical: --tau must be a finite non-negative number")
    return tau


def _read_json(path: str | Path, label: str) -> Any:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise HierarchicalUsageError(f"hierarchical: cannot read {label} {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HierarchicalUsageError(f"hierarchical: malformed JSON in {label} {path}: {exc}") from exc


def _parse_day(value: Any, row: int) -> date:
    if not isinstance(value, str):
        raise HierarchicalUsageError(f"hierarchical: row {row} has a non-string as_of")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HierarchicalUsageError(f"hierarchical: row {row} as_of {value!r} is not a date") from exc


def _parse_number(value: Any, name: str, row: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HierarchicalUsageError(f"hierarchical: feature {name} in row {row} is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise HierarchicalUsageError(f"hierarchical: feature {name} in row {row} is not finite")
    return number


def _parse_label(value: Any, name: str, row: int) -> str:
    if not isinstance(value, str) or not value:
        raise HierarchicalUsageError(f"hierarchical: {name} in row {row} must be a non-empty string")
    return value


def parse_dataset(payload: Any) -> list[TrainingRow]:
    """Turn dataset JSON into rows; every malformed field is an explicit error."""

    if not isinstance(payload, dict):
        raise HierarchicalUsageError("hierarchical: dataset must be a JSON object")
    version = payload.get("version")
    if version != ARTIFACT_VERSION:
        raise HierarchicalUsageError(
            f"hierarchical: unknown dataset version {version}, expected {ARTIFACT_VERSION}"
        )
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise HierarchicalUsageError("hierarchical: dataset.rows must be a list")

    rows: list[TrainingRow] = []
    width = 3 + 1 + len(FEATURES) + 1
    for index, raw in enumerate(raw_rows, start=1):
        if not isinstance(raw, list):
            raise HierarchicalUsageError(f"hierarchical: row {index} must be a list")
        if len(raw) < width:
            missing = _missing_field(len(raw))
            raise HierarchicalDataError(f"hierarchical: missing {missing} in row {index}")
        if len(raw) > width:
            raise HierarchicalUsageError(
                f"hierarchical: row {index} has {len(raw)} fields, expected {width}"
            )
        features = tuple(
            _parse_number(raw[4 + offset], name, index) for offset, name in enumerate(FEATURES)
        )
        outcome = raw[7]
        if isinstance(outcome, bool) or outcome not in (0, 1):
            raise HierarchicalUsageError(
                f"hierarchical: outcome in row {index} must be 0 or 1, got {outcome!r}"
            )
        rows.append(
            TrainingRow(
                as_of=_parse_day(raw[0], index),
                entity=_parse_label(raw[1], "entity", index),
                sector=_parse_label(raw[2], "sector", index),
                regime=_parse_label(raw[3], "regime", index),
                features=(features[0], features[1], features[2]),
                outcome=float(outcome),
            )
        )
    return rows


def _missing_field(length: int) -> str:
    feature_index = length - 4
    if 0 <= feature_index < len(FEATURES):
        return f"feature {FEATURES[feature_index]}"
    return "outcome"


def parse_probes(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        raise HierarchicalUsageError("hierarchical: probes must be an object with a rows list")
    probes: list[dict[str, Any]] = []
    for index, raw in enumerate(payload["rows"], start=1):
        if not isinstance(raw, dict):
            raise HierarchicalUsageError(f"hierarchical: probe {index} must be an object")
        features = raw.get("features")
        if not isinstance(features, dict):
            raise HierarchicalUsageError(f"hierarchical: probe {index} has no features object")
        for name in FEATURES:
            if name not in features:
                raise HierarchicalDataError(f"hierarchical: missing feature {name} in row {index}")
        probes.append(
            {
                "entity": _parse_label(raw.get("entity"), "entity", index),
                "sector": _parse_label(raw.get("sector"), "sector", index),
                "regime": _parse_label(raw.get("regime"), "regime", index),
                "features": tuple(
                    _parse_number(features[name], name, index) for name in FEATURES
                ),
            }
        )
    return probes


def load_dataset(path: str | Path) -> list[TrainingRow]:
    return parse_dataset(_read_json(path, "dataset"))


def load_probes(path: str | Path) -> list[dict[str, Any]]:
    return parse_probes(_read_json(path, "probes"))


def load_dates(path: str | Path) -> list[date]:
    payload = _read_json(path, "dates")
    if not isinstance(payload, list):
        raise HierarchicalUsageError("hierarchical: dates must be a JSON list of timestamps")
    dates: list[date] = []
    for index, value in enumerate(payload, start=1):
        if not isinstance(value, str):
            raise HierarchicalUsageError(f"hierarchical: date {index} must be an ISO timestamp")
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise HierarchicalUsageError(
                f"hierarchical: date {index} {value!r} is not an ISO timestamp"
            ) from exc
        dates.append(utc_date(stamp))
    return dates


def _sorted(rows: Sequence[TrainingRow]) -> list[TrainingRow]:
    """Canonical order: row order in the file cannot change the fit."""

    return sorted(
        rows,
        key=lambda row: (
            row.as_of.isoformat(),
            row.entity,
            row.sector,
            row.regime,
            row.features[0],
            row.features[1],
            row.features[2],
            row.outcome,
        ),
    )


def _standardization(matrix: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mean = matrix.mean(axis=0)
    std = matrix.std(axis=0, ddof=0)
    for index, value in enumerate(std):
        if float(value) <= 0.0:
            raise HierarchicalDataError(
                f"hierarchical: constant feature {FEATURES[index]} in the fit window"
            )
    return mean, std


def _design(
    rows: Sequence[TrainingRow],
    *,
    mean: np.ndarray,
    std: np.ndarray,
    levels: dict[str, tuple[str, ...]],
    include_offsets: bool = True,
) -> np.ndarray:
    entity_index = {name: position for position, name in enumerate(levels["entity"])}
    sector_index = {name: position for position, name in enumerate(levels["sector"])}
    regime_index = {name: position for position, name in enumerate(levels["regime"])}
    features = np.asarray([row.features for row in rows], dtype=float)
    standardized = (features - mean) / std
    columns = [np.ones((len(rows), 1)), standardized]
    if include_offsets:
        for name, index in (
            ("entity", entity_index),
            ("sector", sector_index),
            ("regime", regime_index),
        ):
            one_hot = np.zeros((len(rows), len(index)))
            for position, row in enumerate(rows):
                one_hot[position, index[getattr(row, name)]] = 1.0
            columns.append(one_hot)
    return np.concatenate([np.asarray(column) for column in columns], axis=1)


def _newton(design: np.ndarray, outcomes: np.ndarray, precisions: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    theta = np.zeros(design.shape[1], dtype=float)
    prior = np.diag(precisions)
    hessian = prior
    for _ in range(NEWTON_MAX_ITERATIONS):
        logits = design @ theta
        probabilities = 1.0 / (1.0 + np.exp(-np.clip(logits, -50.0, 50.0)))
        weights = probabilities * (1.0 - probabilities)
        hessian = design.T @ (design * weights[:, None]) + prior
        gradient = design.T @ (outcomes - probabilities) - prior @ theta
        if not np.all(np.isfinite(hessian)) or not np.all(np.isfinite(gradient)):
            raise HierarchicalNumericalError("hierarchical: non-finite Hessian")
        try:
            delta = np.linalg.solve(hessian, gradient)
        except np.linalg.LinAlgError as exc:
            raise HierarchicalNumericalError(
                "hierarchical: singular Hessian in the Newton solve"
            ) from exc
        theta = theta + delta
        if float(np.max(np.abs(delta))) < NEWTON_TOLERANCE:
            probabilities = 1.0 / (1.0 + np.exp(-np.clip(design @ theta, -50.0, 50.0)))
            weights = probabilities * (1.0 - probabilities)
            hessian = design.T @ (design * weights[:, None]) + prior
            if not np.all(np.isfinite(hessian)):
                raise HierarchicalNumericalError("hierarchical: non-finite Hessian")
            return theta, hessian
    raise HierarchicalNumericalError(
        f"hierarchical: Newton did not converge in {NEWTON_MAX_ITERATIONS} iterations"
    )


def fit(rows: Sequence[TrainingRow], as_of: datetime, tau: float = DEFAULT_TAU) -> FittedModel:
    """Fit the pooled model on every row whose outcome existed at ``as_of``."""

    tau = validate_tau(tau)
    day = utc_date(as_of)
    settled = _sorted([row for row in rows if row.resolved_at <= day])
    if len(settled) < 2:
        raise HierarchicalDataError(
            f"hierarchical: fewer than 2 settled rows at as_of {_iso(day)}"
        )

    matrix = np.asarray([row.features for row in settled], dtype=float)
    mean, std = _standardization(matrix)
    levels = {
        "entity": tuple(sorted({row.entity for row in settled})),
        "sector": tuple(sorted({row.sector for row in settled})),
        "regime": tuple(sorted({row.regime for row in settled})),
    }
    outcomes = np.asarray([row.outcome for row in settled], dtype=float)
    offset_count = sum(len(levels[name]) for name in LEVELS)

    if tau == 0.0:
        design = _design(settled, mean=mean, std=std, levels=levels, include_offsets=False)
        precisions = np.full(design.shape[1], GLOBAL_PRIOR_PRECISION, dtype=float)
        theta_global, hessian = _newton(design, outcomes, precisions)
        theta = np.concatenate([theta_global, np.zeros(offset_count, dtype=float)])
        cov = np.zeros((theta.size, theta.size), dtype=float)
        cov[: theta_global.size, : theta_global.size] = np.linalg.inv(hessian)
    else:
        design = _design(settled, mean=mean, std=std, levels=levels)
        precisions = np.concatenate(
            [
                np.full(1 + len(FEATURES), GLOBAL_PRIOR_PRECISION, dtype=float),
                np.full(offset_count, 1.0 / tau**2, dtype=float),
            ]
        )
        theta, hessian = _newton(design, outcomes, precisions)
        cov = np.linalg.inv(hessian)

    if not np.all(np.isfinite(theta)) or not np.all(np.isfinite(cov)):
        raise HierarchicalNumericalError("hierarchical: non-finite posterior")

    card = {
        "name": "hierarchical-logistic",
        "version": "hier-v1",
        "features": list(FEATURES),
        "training_samples": len(settled),
        "tau": tau,
        "global_precision": GLOBAL_PRIOR_PRECISION,
        "ci90_z": CI90_Z,
        "levels": {name: len(levels[name]) for name in LEVELS},
        "limitations": LIMITATIONS,
    }
    return FittedModel(
        levels=levels,
        mean=tuple(float(value) for value in mean),
        std=tuple(float(value) for value in std),
        theta=theta,
        cov=cov,
        card=card,
        n_training=len(settled),
    )


def _predict_one(model: FittedModel, probe: dict[str, Any]) -> dict[str, Any]:
    positions: dict[str, int] = {}
    seen: dict[str, bool] = {}
    for name in LEVELS:
        value = probe[name]
        if value in model.levels[name]:
            positions[name] = model.levels[name].index(value)
            seen[name] = True
        else:
            positions[name] = -1
            seen[name] = False

    standardized = [
        (probe["features"][offset] - model.mean[offset]) / model.std[offset]
        for offset in range(len(FEATURES))
    ]
    design = np.zeros(model.theta.size, dtype=float)
    design[0] = 1.0
    design[1 : 1 + len(FEATURES)] = standardized
    cursor = 1 + len(FEATURES)
    for name in LEVELS:
        position = positions[name]
        if position >= 0:
            design[cursor + position] = 1.0
        cursor += len(model.levels[name])

    eta = float(design @ model.theta)
    variance = float(design @ model.cov @ design)
    if not math.isfinite(eta) or not math.isfinite(variance) or variance < 0.0:
        raise HierarchicalNumericalError("hierarchical: non-finite prediction")
    sd = math.sqrt(variance)
    low = _sigmoid(eta - CI90_Z * sd)
    high = _sigmoid(eta + CI90_Z * sd)
    return {
        "entity": probe["entity"],
        "sector": probe["sector"],
        "regime": probe["regime"],
        "p_up": _sigmoid(eta),
        "ci90": [low, high],
        "sd": sd,
        "entity_seen": seen["entity"],
        "sector_seen": seen["sector"],
        "regime_seen": seen["regime"],
    }


def predict(model: FittedModel, probes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_predict_one(model, dict(probe)) for probe in probes]


def walk_forward(
    rows: Sequence[TrainingRow],
    probes: Sequence[dict[str, Any]],
    dates: Sequence[date],
    tau: float = DEFAULT_TAU,
) -> list[dict[str, Any]]:
    """Refit per date; a standalone fit must reproduce each line exactly."""

    tau = validate_tau(tau)
    ordered: list[tuple[str, int, dict[str, Any]]] = []
    for day in sorted(set(dates)):
        stamp = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
        model = fit(rows, stamp, tau)
        results = predict(model, probes)
        # A refit on reversed rows must reproduce every line: row order cannot
        # leak into a statistic, and if it ever does this is exit 4 rather than a
        # replay that depends on file order.
        replay = predict(fit(list(reversed(rows)), stamp, tau), probes)
        for index, (result, again) in enumerate(zip(results, replay, strict=True)):
            if abs(float(result["p_up"]) - float(again["p_up"])) > REPLAY_TOLERANCE:
                raise HierarchicalNumericalError(
                    "hierarchical: replay mismatch "
                    f"{result['p_up']:.12f} != {again['p_up']:.12f}"
                )
            ordered.append(
                (
                    _iso(day),
                    index,
                    {
                        "as_of": _iso(day),
                        "entity": result["entity"],
                        "p_up": result["p_up"],
                        "ci90": result["ci90"],
                        "sd": result["sd"],
                        "n_training": model.n_training,
                    },
                )
            )
    ordered.sort(key=lambda item: (item[0], item[1]))
    return [line for _, _, line in ordered]


def to_payload(model: FittedModel) -> dict[str, Any]:
    """The artifact: six hashed fields plus the digest over them."""

    body = {
        "version": ARTIFACT_VERSION,
        "card": model.card,
        "levels": {name: list(model.levels[name]) for name in LEVELS},
        "standardization": {
            "mean": list(model.mean),
            "std": list(model.std),
        },
        "theta": [float(value) for value in model.theta],
        "cov": [[float(value) for value in row] for row in model.cov],
    }
    rounded = _round_all(body)
    artifact = dict(rounded)
    artifact["digest"] = hashlib.sha256(_canonical(rounded).encode("utf-8")).hexdigest()
    return artifact


def from_payload(payload: Any) -> FittedModel:
    if not isinstance(payload, dict):
        raise HierarchicalUsageError("hierarchical: model artifact must be a JSON object")
    version = payload.get("version")
    if version != ARTIFACT_VERSION:
        raise HierarchicalUsageError(
            f"hierarchical: unknown artifact version {version}, expected {ARTIFACT_VERSION}"
        )
    expected = payload.get("digest")
    if expected is not None:
        body = {
            key: payload.get(key)
            for key in ("version", "card", "levels", "standardization", "theta", "cov")
        }
        actual = hashlib.sha256(_canonical(_round_all(body)).encode("utf-8")).hexdigest()
        if actual != expected:
            raise HierarchicalDataError(
                f"hierarchical: artifact digest mismatch {expected} != {actual}"
            )
    try:
        levels = {name: tuple(str(value) for value in payload["levels"][name]) for name in LEVELS}
        mean = tuple(float(value) for value in payload["standardization"]["mean"])
        std = tuple(float(value) for value in payload["standardization"]["std"])
        theta = np.asarray(payload["theta"], dtype=float)
        cov = np.asarray(payload["cov"], dtype=float)
        card = dict(payload["card"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HierarchicalUsageError(f"hierarchical: malformed model artifact: {exc}") from exc
    if theta.ndim != 1 or cov.shape != (theta.size, theta.size):
        raise HierarchicalUsageError("hierarchical: model artifact has inconsistent shapes")
    return FittedModel(
        levels=levels,
        mean=mean,
        std=std,
        theta=theta,
        cov=cov,
        card=card,
        n_training=int(card.get("training_samples", 0)),
    )


def write_artifact(payload: dict[str, Any], path: str | Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_canonical(payload) + "\n", encoding="utf-8")


def read_artifact(path: str | Path) -> FittedModel:
    return from_payload(_read_json(path, "model artifact"))
