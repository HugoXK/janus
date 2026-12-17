"""PostgreSQL backend: the optional second engine (#871).

Registration lives in :func:`janus.memory.backends._registry`. Importing this
module must not import the driver: ``psycopg`` is an optional extra, and the
SQLite default has to keep working (and importing nothing Postgres-shaped) on a
plain install. The driver is therefore imported inside :meth:`connect`.
"""

from __future__ import annotations

from typing import Sequence
from urllib.parse import urlsplit

from . import BackendError, name_row_factory, upsert_clause

SCHEME = "postgresql"
INSTALL_HINT = "pip install 'janus[postgres]'"


def _host_only(dsn: str) -> str:
    """Return the host of ``dsn``, without userinfo, path, query or fragment.

    Error messages use this so an operator can find the right server while a
    credential in the DSN can never reach a log or a traceback.
    """

    try:
        parts = urlsplit(dsn)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "the configured host"
    if not host:
        return "the configured host"
    return f"{host}:{port}" if port is not None else host


class PostgresBackend:
    """Open PostgreSQL targets for :class:`janus.memory.store.JanusStore`."""

    name = "postgresql"
    paramstyle = "format"
    row_factory = staticmethod(name_row_factory)

    def normalize(self, dsn: str) -> str:
        """The libpq connection string is already the target it needs."""

        return str(dsn)

    def upsert_clause(self, conflict: str, columns: Sequence[str]) -> str:
        return upsert_clause(conflict, columns)

    def connect(self, target: str, *, read_only: bool = False):
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - depends on the extra
            raise BackendError(
                self.name,
                code="postgres_extra_missing",
                message=(
                    "the PostgreSQL backend needs the optional driver; "
                    f"install it with: {INSTALL_HINT}"
                ),
            ) from exc
        connect_error: str | None = None
        try:
            connection = psycopg.connect(target)
        except Exception as exc:
            # psycopg's own message may echo parts of the DSN. Report the host
            # and the error class only, and raise outside the ``except`` block
            # so the original exception is not kept as ``__cause__`` or
            # ``__context__`` (a formatted chain would print the credentials).
            connect_error = type(exc).__name__
        if connect_error is not None:
            from ...config import ConfigError

            raise ConfigError(
                f"cannot connect to PostgreSQL at {_host_only(target)} "
                f"({connect_error})",
                code="postgres_connect_failed",
            ) from None
        connection.row_factory = name_row_factory
        if read_only:
            # libpq has no ``mode=ro`` flag; the session characteristic is the
            # equivalent promise for commands that must not write (#798).
            connection.read_only = True
        return connection
