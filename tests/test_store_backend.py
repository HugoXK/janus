"""The store backend seam (#577).

``open_store`` must keep behaving exactly as before, while the engine is now a
named, resolvable choice rather than a bare ``sqlite3.connect`` call.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

from janus.memory.backends import BackendError, available_backends, resolve_backend
from janus.memory.backends.sqlite import SqliteBackend
from janus.memory.store import JanusStore, open_store


def test_resolve_memory_and_sqlite_url() -> None:
    memory = resolve_backend(":memory:")
    assert memory.name == "sqlite"
    assert memory.normalize(":memory:") == ":memory:"

    url = resolve_backend("sqlite:///tmp/example.db")
    assert url.name == "sqlite"
    assert url.normalize("sqlite:///tmp/example.db") == "/tmp/example.db"

    # A plain filesystem path is still SQLite, as it always was.
    assert resolve_backend("store.db").name == "sqlite"


def test_postgres_backend_is_registered_and_keeps_the_dsn() -> None:
    """#871 AC1: postgresql resolves to its backend, SQLite stays default."""

    postgres = resolve_backend("postgresql://localhost/janus")
    assert postgres.name == "postgresql"
    assert postgres.normalize("postgresql://localhost/janus") == (
        "postgresql://localhost/janus"
    )
    assert available_backends() == ["sqlite", "postgresql"]
    # Registration must not import the optional driver on the default path.
    assert "psycopg" not in sys.modules


def test_unknown_scheme_is_refused_by_name() -> None:
    with pytest.raises(BackendError) as caught:
        resolve_backend("mysql://localhost/janus")

    error = caught.value
    assert error.code == "backend_unsupported"
    assert error.scheme == "mysql"
    assert error.available == ["sqlite", "postgresql"]
    message = str(error)
    assert "mysql" in message
    assert "postgresql" in message
    # The failure is typed, not a sqlite3 traceback about a missing path.
    assert "unable to open database file" not in message


def test_open_store_still_opens_memory_and_file(tmp_path: Path) -> None:
    memory = open_store(":memory:")
    assert isinstance(memory, JanusStore)
    assert memory.backend == "sqlite"
    assert memory.path == ":memory:"

    db = tmp_path / "state.db"
    store = open_store(str(db))
    assert store.backend == "sqlite"
    assert store.path == str(db)
    from janus.memory.migrations import current_version

    assert current_version(store._conn) >= 1


def test_sqlite_pragmas_are_preserved(tmp_path: Path) -> None:
    db = tmp_path / "pragmas.db"
    store = open_store(str(db))
    raw = store._conn._connection  # the seam keeps one locked connection
    assert raw.row_factory is sqlite3.Row
    assert raw.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    # #577 AC3: the connection is still shareable across HTTP worker threads.
    assert raw.execute("PRAGMA busy_timeout").fetchone()[0] >= 0


def test_open_store_refuses_an_unknown_scheme() -> None:
    assert available_backends() == ["sqlite", "postgresql"]

    with pytest.raises(BackendError):
        open_store("mysql://localhost/janus")


def test_postgres_without_the_driver_is_a_typed_redacted_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#871 AC3: missing extra is named by code, and the DSN never surfaces."""

    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(BackendError) as caught:
        open_store("postgresql://user:secret@db.internal:5432/janus")

    error = caught.value
    assert error.code == "postgres_extra_missing"
    message = str(error)
    assert "postgres" in message
    assert "secret" not in message
    assert "db.internal" not in message


def test_postgres_connection_failure_is_a_redacted_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#871 AC3: a failed connect names the host, never the DSN or its secret."""

    import types

    from janus.config import ConfigError

    def _refuse(dsn: str):
        raise RuntimeError(f"connection failed for {dsn}")

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=_refuse))
    dsn = "postgresql://user:secret@db.internal:5432/janus"
    with pytest.raises(ConfigError) as caught:
        open_store(dsn)

    error = caught.value
    assert error.code == "postgres_connect_failed"
    message = str(error)
    assert "db.internal" in message
    assert "secret" not in message
    assert dsn not in message


def test_postgres_connection_failure_redacts_the_full_exception_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#871 AC3: the original psycopg error (which echoes the DSN) is dropped.

    Formatting the whole chain must not surface the DSN or its password, not
    only the top-level message.
    """

    import traceback
    import types

    from janus.config import ConfigError

    def _refuse(dsn: str):
        raise RuntimeError(f"connection failed for {dsn}")

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=_refuse))
    dsn = "postgresql://user:secret@db.internal:5432/janus"
    with pytest.raises(ConfigError) as caught:
        open_store(dsn)

    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert error.__suppress_context__ is True
    rendered = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )
    assert "db.internal" in rendered
    assert dsn not in rendered
    assert "secret" not in rendered
    assert "user:secret" not in rendered


def test_default_open_imports_no_postgres_code() -> None:
    """#871 AC2: the SQLite default still imports no driver."""

    assert "psycopg" not in sys.modules
    open_store(":memory:").close()
    assert "psycopg" not in sys.modules


class _RecordingBackend:
    """A fake backend that records the read_only flag the store passes."""

    name = "postgresql"

    def __init__(self) -> None:
        self.calls: list[bool] = []

    def normalize(self, dsn: str) -> str:
        return ":memory:"

    def connect(self, target: str, *, read_only: bool = False):
        self.calls.append(read_only)
        # A real SQLite connection so JanusStore.__init__ can migrate it.
        return SqliteBackend().connect(":memory:")


def test_store_propagates_read_only_to_the_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#871 AC5: JanusStore (not just a direct backend call) passes the flag."""

    from janus.memory import backends as seam

    backend = _RecordingBackend()
    monkeypatch.setattr(seam, "_registry", lambda: [backend])

    open_store("postgresql://host/db").close()
    open_store("postgresql://host/db", read_only=True).close()

    assert backend.calls == [False, True]


def test_encryption_still_goes_through_the_store(tmp_path: Path) -> None:
    db = tmp_path / "encrypted.db"
    key = b"k" * 32
    open_store(str(db), master_key=key).close()

    from janus.memory.encryption import KeyMissingError

    with pytest.raises(KeyMissingError):
        open_store(str(db), environ={})

    reopened = open_store(str(db), master_key=key)
    assert reopened.backend == "sqlite"
    reopened.close()
