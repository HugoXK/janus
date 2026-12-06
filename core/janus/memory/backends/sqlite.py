"""SQLite backend: the only registered engine (#577).

The connection settings moved here verbatim from ``JanusStore.__init__`` so
existing stores keep ``check_same_thread=False``, ``row_factory`` of
``sqlite3.Row`` and foreign keys on; a file database also keeps WAL.
"""

from __future__ import annotations

import sqlite3

SCHEME = "sqlite://"
MEMORY = ":memory:"


class SqliteBackend:
    """Open SQLite targets for :class:`janus.memory.store.JanusStore`."""

    name = "sqlite"

    def normalize(self, dsn: str) -> str:
        """Turn ``sqlite:///tmp/x.db`` into ``/tmp/x.db``; leave paths alone."""

        text = str(dsn)
        if text.startswith(SCHEME):
            target = text[len(SCHEME) :]
            return target or MEMORY
        return text

    def connect(self, target: str) -> sqlite3.Connection:
        raw = sqlite3.connect(target, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        if target != MEMORY:
            raw.execute("PRAGMA journal_mode = wal")
        return raw
