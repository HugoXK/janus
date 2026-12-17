"""Backend seam for the point-in-time store (#577).

``JanusStore`` used to call ``sqlite3.connect`` directly, which made the choice
of engine invisible. This package names the seam: :func:`resolve_backend` maps
a DSN to a backend object, and the store opens its connection through that
object. SQLite is the default backend and PostgreSQL is the optional second
engine (#871); a later card adds an engine by appending to ``_registry()`` and
nothing else.
"""

from __future__ import annotations

from typing import Any, Protocol, Sequence, runtime_checkable

#: Backend for targets with no scheme; the local-first default.
DEFAULT_BACKEND = "sqlite"


class Row:
    """A result row indexable by column name and by position (#872).

    SQLite returns ``sqlite3.Row`` and psycopg returns tuples by default; the
    store's row accessors use ``row["col"]`` and callers also read ``row[0]``.
    This adapter gives both backends the same surface, including ``keys()``
    and iteration like ``sqlite3.Row``.
    """

    __slots__ = ("_names", "_values", "_by_name")

    def __init__(self, description: Any, values: Sequence[Any]) -> None:
        names = []
        for column in description or ():
            name = getattr(column, "name", None)
            if name is None:
                name = column if isinstance(column, str) else column[0]
            names.append(str(name))
        self._names = tuple(names)
        self._values = tuple(values)
        self._by_name = {name: index for index, name in enumerate(self._names)}
        self._by_name.update({name.lower(): index for index, name in enumerate(self._names)})

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            try:
                index = self._by_name[key]
            except KeyError:
                try:
                    index = self._by_name[key.lower()]
                except KeyError:
                    raise IndexError(key) from None
            return self._values[index]
        return self._values[key]

    def keys(self) -> list[str]:
        return list(self._names)

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Row):
            return self._values == other._values and self._names == other._names
        return NotImplemented


def name_row_factory(cursor: Any):
    """psycopg row factory returning :class:`Row` for each result row."""

    description = getattr(cursor, "description", None)

    def make_row(values: Sequence[Any]) -> Row:
        return Row(description, values)

    return make_row


def upsert_clause(conflict: str, columns: Sequence[str]) -> str:
    """The portable ``ON CONFLICT`` tail for an upsert of one row (#872)."""

    updates = ", ".join(
        f"{column} = excluded.{column}" for column in columns if column != conflict
    )
    if not updates:
        return f"ON CONFLICT ({conflict}) DO NOTHING"
    return f"ON CONFLICT ({conflict}) DO UPDATE SET {updates}"


class BackendError(ValueError):
    """A DSN that names no registered backend.

    ``code`` is stable for callers (``backend_unsupported`` for an unknown
    scheme today), ``scheme`` is the offending token and ``available`` lists
    what this build supports, so the message never degrades into a ``sqlite3``
    traceback or a silent fallback to a file named after the DSN. A backend
    that fails for another reason (a missing optional driver, a refused
    connection) passes its own ``message`` with a more specific ``code``.
    """

    def __init__(
        self,
        scheme: str,
        *,
        code: str = "backend_unsupported",
        available: tuple[str, ...] | list[str] = (),
        message: str | None = None,
    ) -> None:
        self.code = code
        self.scheme = scheme
        self.available = list(available) or available_backends()
        super().__init__(
            message
            if message is not None
            else (
                f"unsupported store backend {scheme!r}; "
                f"available backends: {self.available}"
            )
        )


@runtime_checkable
class Backend(Protocol):
    """The engine contract the store needs."""

    name: str
    #: DB-API paramstyle the engine accepts: ``qmark`` (SQLite) or ``format``.
    paramstyle: str

    def normalize(self, dsn: str) -> str:
        """Return the engine-specific target (a path for SQLite)."""

    def connect(self, target: str, *, read_only: bool = False):
        """Open one connection configured the way the store expects.

        ``read_only`` opens an existing database without the engine's write
        setup (SQLite: ``mode=ro``, no ``journal_mode`` pragma), for commands
        that promise not to write (#798).
        """

    def upsert_clause(self, conflict: str, columns: Sequence[str]) -> str:
        """Return the ``ON CONFLICT`` tail that replaces one conflicting row."""


def _registry() -> list[Backend]:
    # Imported lazily so ``backends`` stays importable without sqlite3 loaded
    # by an engine that is not selected.
    from .postgres import PostgresBackend
    from .sqlite import SqliteBackend

    # PostgreSQL only registers an engine here; importing the module does not
    # import ``psycopg`` (see postgres.connect), so the default path stays free
    # of the optional driver.
    return [SqliteBackend(), PostgresBackend()]


def available_backends() -> list[str]:
    """Names of the registered backends, in registration order."""

    return [backend.name for backend in _registry()]


def resolve_backend(dsn: str, *, available: list[str] | None = None) -> Backend:
    """Map ``dsn`` to a registered backend or raise :class:`BackendError`.

    ``":memory:"`` and any plain filesystem path stay SQLite. A DSN with a
    scheme (``scheme://...``) is accepted only when that scheme is registered,
    so an unknown scheme (``mysql://...``) fails by name instead of being
    treated as a path, while ``postgresql://...`` resolves to the optional
    PostgreSQL backend (#871).
    """

    text = str(dsn)
    names = available if available is not None else available_backends()
    if "://" not in text:
        return _by_name(DEFAULT_BACKEND, names)

    scheme = text.split("://", 1)[0]
    return _by_name(scheme, names)


def _by_name(scheme: str, names: list[str]) -> Backend:
    for backend in _registry():
        if backend.name == scheme:
            return backend
    raise BackendError(scheme, available=names)
