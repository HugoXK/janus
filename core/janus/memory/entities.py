from __future__ import annotations

import builtins
import re

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from .models import as_of_stamp
from .store import JanusStore

_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")

#: The one form an entity id can take, and the form ``janus://stock/{entity}``
#: reads: a leading ASCII letter or digit, then up to 63 more from a closed set.
#: The colon is here for ``panel:market``/``panel:sector``; whitespace, quotes
#: and shell metacharacters are out by construction. The write side and the read
#: side must accept exactly this set, or an id can be stored and never read back
#: (#445).
ENTITY_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"

_ENTITY_ID_RE = re.compile(ENTITY_ID_PATTERN)

#: How much of an offending value a refusal echoes. A caller can hand in a
#: thousand-character id, and neither a terminal nor a log line should take it.
_ECHO_LIMIT = 80


class EntityIdError(ValueError):
    """Raised when an entity id is outside the one addressable form."""


def check_entity_id(value: Any, *, label: str = "entity id") -> str:
    """Refuse an entity id that would be stored but never readable.

    Returns the value unchanged on success: there is no trimming, case folding,
    or ``/``-to-``-`` rewrite, because a silent rewrite would split one security
    into two ids. The refusal names the pattern and echoes a bounded ``repr``.
    """

    if isinstance(value, str) and _ENTITY_ID_RE.fullmatch(value):
        return value
    raise EntityIdError(_entity_id_message(value, label=label))


def _entity_id_message(value: Any, *, label: str) -> str:
    shown = repr(value)
    if len(shown) > _ECHO_LIMIT:
        shown = shown[: _ECHO_LIMIT - 1] + "\u2026"
    message = f"{label} must match {ENTITY_ID_PATTERN}, got {shown}"
    if not isinstance(value, str):
        return message
    if value.startswith("^"):
        return message + (
            "; an index is not a stock entity - read the market panel's indices"
            " (panel:market) instead"
        )
    candidate = value.replace("/", "-")
    if candidate != value and _ENTITY_ID_RE.fullmatch(candidate):
        return message + (
            f"; use the data-source form {candidate!r} for a share class"
            " (the symbol column may keep the exchange spelling)"
        )
    return message



def _quote_identifier(name: str) -> str:
    """Quote one sqlite_master identifier for a read-only PRAGMA/SELECT (#927)."""

    return '"' + name.replace('"', '""') + '"'


def audit_entity_ids(store: JanusStore) -> dict[str, Any]:
    """Read-only audit of stored ``entity_id`` values outside the charset (#927).

    Tables are discovered from ``sqlite_master`` (never a hand-written list), in
    name order, and only tables with an ``entity_id`` column are reported. The
    audit issues SELECT/PRAGMA reads only: it does not insert, update, delete,
    migrate or repair anything. Samples are the distinct nonconforming values as
    text, sorted, capped at five per table, so repeated runs are byte-identical.
    """

    connection = store.connection
    discovered = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    tables: list[dict[str, Any]] = []
    total_rows = 0
    total_nonconforming = 0
    for (table,) in discovered:
        quoted = _quote_identifier(str(table))
        columns = {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({quoted})").fetchall()
        }
        if "entity_id" not in columns:
            continue
        rows = 0
        nonconforming = 0
        samples: set[str] = set()
        for (value,) in connection.execute(
            f"SELECT entity_id FROM {quoted}"  # noqa: S608  # table name comes from sqlite_master and is double-quote escaped; no caller text
        ).fetchall():
            rows += 1
            if isinstance(value, str) and _ENTITY_ID_RE.fullmatch(value):
                continue
            nonconforming += 1
            # The stored value is shown as text; the audit reports no other column.
            samples.add(value if isinstance(value, str) else str(value))
        tables.append(
            {
                "table": str(table),
                "rows": rows,
                "nonconforming": nonconforming,
                "samples": sorted(samples)[:5],
            }
        )
        total_rows += rows
        total_nonconforming += nonconforming
    return {
        "pattern": ENTITY_ID_PATTERN,
        "tables": tables,
        "total_rows": total_rows,
        "total_nonconforming": total_nonconforming,
    }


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

    def list(self, limit: int = 200, offset: int = 0) -> list[Entity]:
        """One page of entities in id order (#492).

        ``id`` is the primary key, so the order is already total; the page is a
        SQL ``LIMIT``/``OFFSET``, never a slice of a fully materialised table.
        """

        if limit < 0:
            raise ValueError("limit must be >= 0")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        rows = self.store.connection.execute(
            "SELECT id, name, ticker, cik, sector, industry FROM entity "
            "ORDER BY id LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return [self._row_to_entity(row) for row in rows]

    def list_visible(
        self, as_of: datetime, limit: int = 200, offset: int = 0
    ) -> builtins.list[Entity]:
        """One page of the entities an observation at or before ``as_of`` names.

        The observation join runs in the same statement as the page, so an id
        that has observations but no entity row cannot spend a slot of the
        bound: the old shape paged the id list first and dropped the dangling
        ids afterwards, which shortened the page and let ``has_more`` claim a
        page that did not exist (#531, R1 finding B1). Observations carry no
        foreign key and ``import_snapshot`` imports them without entities, so
        that shape is reachable.
        """

        if limit < 0:
            raise ValueError("limit must be >= 0")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        rows = self.store.connection.execute(
            "SELECT id, name, ticker, cik, sector, industry FROM entity "
            "WHERE id IN ("
            "SELECT entity_id FROM observation WHERE published_at <= ?"
            ") ORDER BY id LIMIT ? OFFSET ?",
            (as_of_stamp(as_of), limit, offset),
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
