"""SQLite backend: the only registered engine (#577).

The connection settings moved here verbatim from ``JanusStore.__init__`` so
existing stores keep ``check_same_thread=False``, ``row_factory`` of
``sqlite3.Row`` and foreign keys on; a file database also keeps WAL.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Sequence

from . import upsert_clause

SCHEME = "sqlite://"
MEMORY = ":memory:"


class SqliteBackend:
    """Open SQLite targets for :class:`janus.memory.store.JanusStore`."""

    name = "sqlite"
    paramstyle = "qmark"
    row_factory = sqlite3.Row

    def normalize(self, dsn: str) -> str:
        """Turn ``sqlite:///tmp/x.db`` into ``/tmp/x.db``; leave paths alone."""

        text = str(dsn)
        if text.startswith(SCHEME):
            target = text[len(SCHEME) :]
            return target or MEMORY
        return text

    def upsert_clause(self, conflict: str, columns: Sequence[str]) -> str:
        return upsert_clause(conflict, columns)

    def connect(self, target: str, *, read_only: bool = False) -> sqlite3.Connection:
        if read_only:
            # ``mode=ro`` for a command that must not write: the connection
            # still reads the WAL sidecar a live writer has not checkpointed,
            # and it neither sets ``journal_mode`` nor checkpoints on close
            # (#798). SQLite may refresh the transient ``-shm`` file; the
            # database file itself is untouched.
            if target == MEMORY:
                raise ValueError("an in-memory store cannot be opened read-only")
            uri = f"{Path(target).resolve().as_uri()}?mode=ro"
            raw = sqlite3.connect(uri, uri=True, check_same_thread=False)
            raw.row_factory = sqlite3.Row
            raw.execute("PRAGMA foreign_keys = ON")
            return raw
        raw = sqlite3.connect(target, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        if target != MEMORY:
            raw.execute("PRAGMA journal_mode = wal")
        return raw
