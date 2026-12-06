"""Generation lineage for evolved personas.

A generation is one saved persona version plus the version it evolved from.
Callers write generations (``Persona.rules["parent_id"]`` and
``Persona.rules["fitness"]``); this module only reads them, so lineage needs no
new table and no schema migration.

Contract
--------
- ``rules["parent_id"]`` is absent (or ``None``) for a root and otherwise names
  an existing persona. A dangling reference is an explicit
  :class:`LineageGapError`; it is never silently treated as a root.
- Fitness metrics are recorded by the caller under ``rules["fitness"]``, keyed
  by an existing metric name (``calibration`` or ``drawdown``). This module
  never invents a metric and never re-derives drawdown: callers record it with
  :func:`fitness_from_returns`, which delegates to
  :func:`janus.persona.tournament.max_drawdown`.
- Every read takes ``as_of``. A generation created after that instant is an
  explicit gap rather than a silently included row.
- :func:`compare_generations` reports every requested generation. There is no
  "best" or "top" filter, and a generation missing the requested metric keeps
  its row (``value is None``) and is listed in ``skipped``.

Operational cost: one SQLite primary-key lookup per generation on the path.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from ..memory.models import Persona
from ..memory.store import JanusStore
from .tournament import max_drawdown

METRICS: tuple[str, ...] = ("calibration", "drawdown")


class LineageError(ValueError):
    """Base class for lineage failures that callers must handle explicitly."""


class LineageCycleError(LineageError):
    """A generation chain points back to itself."""


class LineageGapError(LineageError):
    """A generation or one of its parents does not exist."""


@dataclass(frozen=True)
class Generation:
    """One persona version and the version it evolved from."""

    persona_id: str
    parent_id: str | None
    created_at: datetime
    fitness: dict[str, float]

    def __post_init__(self) -> None:
        if not isinstance(self.persona_id, str) or not self.persona_id:
            raise ValueError("persona_id must be a non-empty string")
        if self.parent_id is not None and (
            not isinstance(self.parent_id, str) or not self.parent_id
        ):
            raise ValueError("parent_id must be None or a non-empty string")
        if self.created_at is None:
            raise ValueError("created_at is required")
        if not isinstance(self.created_at, datetime):
            raise ValueError("created_at must be a datetime")
        if self.created_at.tzinfo is None or self.created_at.tzinfo.utcoffset(
            self.created_at
        ) is None:
            raise ValueError("created_at must be timezone-aware")
        if not isinstance(self.fitness, dict):
            raise ValueError("fitness must be a mapping of metric name to number")
        normalized: dict[str, float] = {}
        for key, value in self.fitness.items():
            if not isinstance(key, str) or not key:
                raise ValueError("fitness keys must be non-empty metric names")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"fitness[{key!r}] must be a number")
            normalized[key] = float(value)
        object.__setattr__(self, "fitness", normalized)

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "parent_id": self.parent_id,
            "created_at": self.created_at.isoformat(),
            "fitness": {key: self.fitness[key] for key in sorted(self.fitness)},
        }


@dataclass(frozen=True)
class GenerationRow:
    """One requested generation and its value for the compared metric."""

    persona_id: str
    parent_id: str | None
    created_at: datetime
    value: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona_id": self.persona_id,
            "parent_id": self.parent_id,
            "created_at": self.created_at.isoformat(),
            "value": self.value,
        }


@dataclass(frozen=True)
class GenerationSkip:
    """A reported generation whose fitness lacks the requested metric."""

    persona_id: str
    reason: str


@dataclass(frozen=True)
class GenerationComparison:
    """Every requested generation, plus the ones missing the metric."""

    metric: str
    rows: tuple[GenerationRow, ...]
    skipped: tuple[GenerationSkip, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "rows": [row.to_dict() for row in self.rows],
            "skipped": [
                {"persona_id": item.persona_id, "reason": item.reason}
                for item in self.skipped
            ],
        }


def fitness_from_returns(
    returns: Sequence[float], *, calibration: float | None = None
) -> dict[str, float]:
    """Record fitness for a generation, reusing the tournament drawdown."""

    if not returns:
        raise ValueError("returns must not be empty")
    fitness = {"drawdown": max_drawdown(returns)}
    if calibration is not None:
        fitness["calibration"] = float(calibration)
    return fitness


PERSONA_REQUIRED_FIELDS: tuple[str, ...] = tuple(
    name for name, model_field in Persona.model_fields.items() if model_field.is_required()
)


def canonical_persona_json(persona: Persona) -> str:
    """The canonical JSON text for a persona version.

    Keys are sorted at every level, items use ``","``/``":"`` separators with no
    spaces, and list order is preserved. The payload is the persona artifact's
    own fields (including its ``created_at``); it is never the store row's
    ``created_at`` or a wall-clock value read at digest time. This string is the
    canonical identity a promotion or report refers to.
    """

    missing = [
        name for name in PERSONA_REQUIRED_FIELDS if getattr(persona, name, None) is None
    ]
    if missing:
        raise ValueError(
            "persona is missing required field " + ", ".join(repr(name) for name in missing)
        )
    payload = persona.model_dump(mode="json")
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def persona_digest(persona: Persona) -> str:
    """Lowercase hex sha256 of :func:`canonical_persona_json`."""

    canonical = canonical_persona_json(persona)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_as_of(as_of: datetime | None) -> None:
    if as_of is None:
        return
    if not isinstance(as_of, datetime):
        raise ValueError("as_of must be a datetime")
    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise ValueError("as_of must be timezone-aware")


def _persona_at(store: JanusStore, persona_id: str, as_of: datetime | None) -> Persona:
    persona = store.get_persona(persona_id)
    if persona is None:
        raise LineageGapError(f"lineage gap: persona {persona_id!r} does not exist")
    if as_of is not None and persona.created_at > as_of:
        raise LineageGapError(
            f"lineage gap: persona {persona_id!r} was created at "
            f"{persona.created_at.isoformat()} and does not exist as of "
            f"{as_of.isoformat()}"
        )
    return persona


def _parent_id(persona: Persona) -> str | None:
    value = persona.rules.get("parent_id")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"persona {persona.id!r} rules['parent_id'] must be a non-empty string"
        )
    return value


def _generation(persona: Persona) -> Generation:
    fitness = persona.rules.get("fitness", {})
    if not isinstance(fitness, dict):
        raise ValueError(
            f"persona {persona.id!r} rules['fitness'] must be a mapping"
        )
    return Generation(
        persona_id=persona.id,
        parent_id=_parent_id(persona),
        created_at=persona.created_at,
        fitness=fitness,
    )


def lineage(
    store: JanusStore, persona_id: str, *, as_of: datetime | None = None
) -> list[Generation]:
    """Return the generation chain for ``persona_id`` from root to leaf."""

    if not isinstance(persona_id, str) or not persona_id:
        raise ValueError("persona_id must be a non-empty string")
    _require_as_of(as_of)
    chain: list[Generation] = []
    seen: dict[str, int] = {}
    current: str | None = persona_id
    while current is not None:
        if current in seen:
            loop = [item.persona_id for item in chain[seen[current]:]] + [current]
            raise LineageCycleError("lineage cycle: " + " -> ".join(loop))
        persona = _persona_at(store, current, as_of)
        seen[current] = len(chain)
        chain.append(_generation(persona))
        current = _parent_id(persona)
    chain.reverse()
    return chain


def compare_generations(
    store: JanusStore,
    persona_ids: Sequence[str],
    *,
    metric: str,
    as_of: datetime | None = None,
) -> GenerationComparison:
    """Compare every requested generation on one recorded fitness metric."""

    if metric not in METRICS:
        raise ValueError(
            f"unknown metric {metric!r}; expected one of: {', '.join(METRICS)}"
        )
    if not persona_ids:
        raise ValueError("at least one persona_id is required")
    ids = list(persona_ids)
    duplicates = sorted({item for item in ids if ids.count(item) > 1})
    if duplicates:
        raise ValueError("duplicate persona_ids: " + ", ".join(duplicates))
    _require_as_of(as_of)

    rows: list[GenerationRow] = []
    skipped: list[GenerationSkip] = []
    for requested in ids:
        chain = lineage(store, requested, as_of=as_of)
        generation = chain[-1]
        value = generation.fitness.get(metric)
        rows.append(
            GenerationRow(
                persona_id=generation.persona_id,
                parent_id=generation.parent_id,
                created_at=generation.created_at,
                value=value,
            )
        )
        if value is None:
            skipped.append(
                GenerationSkip(
                    persona_id=generation.persona_id,
                    reason=(
                        f"metric {metric!r} is not recorded for generation "
                        f"{generation.persona_id!r}"
                    ),
                )
            )
    rows.sort(key=lambda row: (row.created_at, row.persona_id))
    skipped.sort(key=lambda item: item.persona_id)
    return GenerationComparison(
        metric=metric, rows=tuple(rows), skipped=tuple(skipped)
    )
