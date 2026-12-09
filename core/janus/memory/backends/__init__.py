"""Backend seam for the point-in-time store (#577).

``JanusStore`` used to call ``sqlite3.connect`` directly, which made the choice
of engine invisible. This package names the seam: :func:`resolve_backend` maps
a DSN to a backend object, and the store opens its connection through that
object. SQLite is the only registered backend; a later card adds an engine by
appending to ``_BACKENDS`` and nothing else.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

#: Backends this build can open. Only SQLite until a later card adds more.
DEFAULT_BACKEND = "sqlite"


class BackendError(ValueError):
    """A DSN that names no registered backend.

    ``code`` is stable for callers (``backend_unsupported`` today), ``scheme``
    is the offending token and ``available`` lists what this build supports, so
    the message never degrades into a ``sqlite3`` traceback or a silent
    fallback to a file named after the DSN.
    """

    def __init__(
        self,
        scheme: str,
        *,
        code: str = "backend_unsupported",
        available: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.code = code
        self.scheme = scheme
        self.available = list(available) or available_backends()
        super().__init__(
            f"unsupported store backend {scheme!r}; "
            f"available backends: {self.available}"
        )


@runtime_checkable
class Backend(Protocol):
    """The two things the store needs from an engine."""

    name: str

    def normalize(self, dsn: str) -> str:
        """Return the engine-specific target (a path for SQLite)."""

    def connect(self, target: str, *, read_only: bool = False):
        """Open one connection configured the way the store expects.

        ``read_only`` opens an existing database without the engine's write
        setup (SQLite: ``mode=ro``, no ``journal_mode`` pragma), for commands
        that promise not to write (#798).
        """


def _registry() -> list[Backend]:
    # Imported lazily so ``backends`` stays importable without sqlite3 loaded
    # by an engine that is not selected.
    from .sqlite import SqliteBackend

    return [SqliteBackend()]


def available_backends() -> list[str]:
    """Names of the registered backends, in registration order."""

    return [backend.name for backend in _registry()]


def resolve_backend(dsn: str, *, available: list[str] | None = None) -> Backend:
    """Map ``dsn`` to a registered backend or raise :class:`BackendError`.

    ``":memory:"`` and any plain filesystem path stay SQLite. A DSN with a
    scheme (``scheme://...``) is accepted only when that scheme is registered,
    so ``postgresql://...`` fails by name instead of being treated as a path.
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
