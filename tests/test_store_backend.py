"""The store backend seam (#577).

``open_store`` must keep behaving exactly as before, while the engine is now a
named, resolvable choice rather than a bare ``sqlite3.connect`` call.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from janus.memory.backends import BackendError, available_backends, resolve_backend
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


def test_unknown_scheme_is_refused_by_name() -> None:
    with pytest.raises(BackendError) as caught:
        resolve_backend("postgresql://localhost/janus")

    error = caught.value
    assert error.code == "backend_unsupported"
    assert error.scheme == "postgresql"
    assert error.available == ["sqlite"]
    message = str(error)
    assert "postgresql" in message
    assert "sqlite" in message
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


def test_only_sqlite_is_registered() -> None:
    assert available_backends() == ["sqlite"]

    with pytest.raises(BackendError):
        open_store("mysql://localhost/janus")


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
