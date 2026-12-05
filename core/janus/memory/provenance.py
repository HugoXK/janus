from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from .models import Observation, as_of_stamp
from .store import JanusStore


class ProvenanceError(KeyError):
    """Raised when a citation cannot resolve to a known observation."""


@dataclass(frozen=True)
class Provenance:
    observation: Observation

    @property
    def citation(self) -> str:
        obs = self.observation
        where = obs.raw_uri or obs.raw_hash
        return f"{obs.source} {obs.published_at.isoformat()} {where}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation": self.observation.model_dump(mode="json"),
            "citation": self.citation,
        }


class ProvenanceTracer:
    """Resolve a claim or observation to its source record."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def trace(
        self, observation_id: str, *, as_of: Optional[datetime] = None
    ) -> Optional[Provenance]:
        """Resolve an observation, hiding evidence published after ``as_of``.

        An invisible observation returns ``None`` — the same path as "not
        found" — so a caller does not have to catch a second exception; the
        stricter wording lives in :meth:`require` (#524).
        """

        observation = self.store.get_observation(observation_id)
        if observation is None:
            return None
        if as_of is not None and observation.published_at > as_of:
            return None
        return Provenance(observation)

    def require(
        self, observation_id: str, *, as_of: Optional[datetime] = None
    ) -> Provenance:
        """Resolve an observation or explain why it is not citable yet."""

        observation = self.store.get_observation(observation_id)
        if observation is None:
            raise ProvenanceError(f"observation not found: {observation_id}")
        if as_of is not None and observation.published_at > as_of:
            raise ProvenanceError(
                f"observation {observation_id} was published at "
                f"{observation.published_at.isoformat()}, after the --as-of cut "
                f"{as_of.isoformat()}"
            )
        return Provenance(observation)

    def catalog(
        self, limit: int = 200, *, as_of: Optional[datetime] = None
    ) -> list[Provenance]:
        """The most recent observations, optionally from before ``as_of``.

        ``limit`` applies after the cut, so a cut view returns the newest rows
        that were visible then instead of a short page of an unfiltered list
        (#524).
        """

        if limit < 0:
            raise ValueError("limit must be >= 0")
        sql = "SELECT * FROM observation"
        params: list[object] = []
        if as_of is not None:
            sql += " WHERE published_at <= ?"
            params.append(as_of_stamp(as_of))
        sql += " ORDER BY published_at DESC, id LIMIT ?"
        params.append(limit)
        rows = self.store.connection.execute(sql, params).fetchall()
        return [
            Provenance(self.store._row_to_observation(row))
            for row in rows
        ]

    def search(
        self,
        entity_id: str,
        text: str,
        as_of: datetime,
        limit: int = 20,
    ) -> list[Provenance]:
        observations = self.store.search_observations(
            entity_id=entity_id,
            text=text,
            as_of=as_of,
            limit=limit,
        )
        return [Provenance(observation) for observation in observations]
