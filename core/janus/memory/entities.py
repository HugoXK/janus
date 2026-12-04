from __future__ import annotations

import builtins
import re

from dataclasses import dataclass
from typing import Any, Optional

from .store import JanusStore

_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")

#: The one addressable form of an entity id — the same closed set the read side
#: (`janus://stock/{entity}`, `core/janus/mcp/service.py::_PANEL_ENTITY`) accepts.
#: A write-side id that fails this can be stored and never read back, which is
#: the bug this constant closes; the tests assert the two patterns are equal.
ENTITY_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"

_ENTITY_ID_RE = re.compile(ENTITY_ID_PATTERN)

#: A `:` is reserved for the panel ids the market/sector resources address.
_PANEL_HINT = "indices are addressed through the market panel (`panel:market`), not as stock entities"


class EntityIdError(ValueError):
    """An entity id outside the addressable charset, or not a string at all."""


def check_entity_id(value: Any, *, label: str = "entity id") -> str:
    """Return ``value`` unchanged, or refuse it and say why.

    No normalisation: no strip, no case folding, no ``/``→``-`` rewrite. A silent
    rewrite splits one security into two ids, which is harder to find than a
    refusal. The message always carries the pattern, so a caller learns the rule
    from the error rather than from docs.
    """

    if not isinstance(value, str) or not _ENTITY_ID_RE.fullmatch(value):
        message = f"{label} must match {ENTITY_ID_PATTERN}, got {repr(value)[:80]}"
        if isinstance(value, str) and value.startswith("^"):
            message += f"; {_PANEL_HINT}"
        elif isinstance(value, str) and "/" in value:
            message += f"; use the data-source form {value.replace('/', '-')!r}"
        raise EntityIdError(message)
    return value


def normalize_text(text: str) -> str:
    """The one canonical projection for alias and headline matching.

    Casefolds, maps every run of non-alphanumerics to one space, and trims. A
    stored alias key and a headline go through this same function, so an index
    built from ``entity_alias`` matches the adapter's headlines by construction.
    """

    return _NON_ALNUM_RE.sub(" ", str(text or "").casefold()).strip()


def normalize_alias(alias: str) -> str:
    return normalize_text(alias)


def _legacy_normalize_alias(alias: str) -> str:
    """Read-only compatibility with rows stored before the shared projection.

    Those rows kept punctuation in ``entity_alias.normalized``; new rows use
    :func:`normalize_text`.
    """

    return " ".join(alias.strip().casefold().split())


@dataclass(frozen=True)
class Entity:
    id: str
    name: str
    ticker: Optional[str] = None
    cik: Optional[str] = None
    sector: Optional[str] = None
    industry: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "ticker": self.ticker,
            "cik": self.cik,
            "sector": self.sector,
            "industry": self.industry,
        }


@dataclass(frozen=True)
class EntityAlias:
    alias: str
    entity_id: str
    source: str
    normalized: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"alias": self.alias, "entity_id": self.entity_id, "source": self.source}


class EntityGraph:
    """A small entity/alias graph for tickers, CIKs, and names."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def upsert(self, entity: Entity) -> None:
        check_entity_id(entity.id)
        self.store.connection.execute(
            """
            INSERT INTO entity (id, name, ticker, cik, sector, industry)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                ticker = excluded.ticker,
                cik = excluded.cik,
                sector = excluded.sector,
                industry = excluded.industry
            """,
            (
                entity.id,
                entity.name,
                entity.ticker,
                entity.cik,
                entity.sector,
                entity.industry,
            ),
        )
        self.store.connection.commit()

    def add_alias(self, alias: str, entity_id: str, source: str = "manual") -> None:
        check_entity_id(entity_id)
        normalized = normalize_alias(alias)
        if not normalized:
            raise ValueError("alias must not be empty")
        self.store.connection.execute(
            """
            INSERT INTO entity_alias (alias, normalized, entity_id, source)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(normalized) DO UPDATE SET
                alias = excluded.alias,
                entity_id = excluded.entity_id,
                source = excluded.source
            """,
            (alias.strip(), normalized, entity_id, source),
        )
        self.store.connection.commit()

    def get(self, entity_id: str) -> Optional[Entity]:
        row = self.store.connection.execute(
            "SELECT * FROM entity WHERE id = ?", (entity_id,)
        ).fetchone()
        return self._row_to_entity(row) if row else None

    def resolve(self, alias: str) -> Optional[Entity]:
        normalized = normalize_alias(alias)
        row = self._resolve_normalized(normalized)
        if row is None:
            legacy = _legacy_normalize_alias(alias)
            if legacy != normalized:
                row = self._resolve_normalized(legacy)
        return self._row_to_entity(row) if row else None

    def _resolve_normalized(self, normalized: str):
        return self.store.connection.execute(
            """
            SELECT entity.* FROM entity
            JOIN entity_alias ON entity_alias.entity_id = entity.id
            WHERE entity_alias.normalized = ?
            """,
            (normalized,),
        ).fetchone()

    def list(self, limit: int = 200) -> list[Entity]:
        if limit < 0:
            raise ValueError("limit must be >= 0")
        rows = self.store.connection.execute(
            "SELECT id, name, ticker, cik, sector, industry FROM entity "
            "ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._row_to_entity(row) for row in rows]

    def aliases(self, entity_id: str) -> builtins.list[EntityAlias]:
        rows = self.store.connection.execute(
            "SELECT alias, normalized, entity_id, source FROM entity_alias "
            "WHERE entity_id = ? ORDER BY alias",
            (entity_id,),
        ).fetchall()
        return [
            EntityAlias(
                alias=row["alias"],
                entity_id=row["entity_id"],
                source=row["source"],
                normalized=row["normalized"],
            )
            for row in rows
        ]

    def all_aliases(self) -> builtins.list[EntityAlias]:
        """Every alias with its stored normalized key, ordered for a stable build."""

        rows = self.store.connection.execute(
            "SELECT alias, normalized, entity_id, source FROM entity_alias "
            "ORDER BY entity_id, alias"
        ).fetchall()
        return [
            EntityAlias(
                alias=row["alias"],
                entity_id=row["entity_id"],
                source=row["source"],
                normalized=row["normalized"],
            )
            for row in rows
        ]

    @staticmethod
    def _row_to_entity(row) -> Entity:
        return Entity(
            id=row["id"],
            name=row["name"],
            ticker=row["ticker"],
            cik=row["cik"],
            sector=row["sector"],
            industry=row["industry"],
        )
