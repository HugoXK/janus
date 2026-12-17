"""Migration idempotence on both store backends (#873).

Opening an already-current store must not re-run any schema DDL. The test
records every statement executed while opening the store a second time and
asserts the DDL list is empty, on SQLite and PostgreSQL alike.
"""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from janus.memory.migrations import LATEST_VERSION
from janus.memory.store import JanusStore

DDL = re.compile(r"^\s*(CREATE|ALTER|DROP|TRUNCATE|COMMENT|GRANT|REVOKE)\b", re.IGNORECASE)
COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


def _is_ddl(sql: str) -> bool:
    return DDL.match(COMMENT.sub(" ", sql)) is not None


class _RecordingConnection:
    """Proxy around a real driver connection that records executed SQL."""

    def __init__(self, raw: Any, log: list[str]) -> None:
        self._raw = raw
        self._log = log

    def execute(self, sql: str, *args: Any, **kwargs: Any):
        self._log.append(sql)
        return self._raw.execute(sql, *args, **kwargs)

    def executemany(self, sql: str, *args: Any, **kwargs: Any):
        self._log.append(sql)
        return self._raw.executemany(sql, *args, **kwargs)

    def executescript(self, sql: str, *args: Any, **kwargs: Any):
        self._log.append(sql)
        return self._raw.executescript(sql, *args, **kwargs)

    def __enter__(self):
        self._raw.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._raw.__exit__(exc_type, exc, tb)

    def __getattr__(self, name: str):
        return getattr(self._raw, name)


class _RecordingBackend:
    """Proxy around a resolved backend whose connection records SQL."""

    def __init__(self, backend: Any, log: list[str]) -> None:
        self._backend = backend
        self._log = log

    def connect(self, target: str, *, read_only: bool = False):
        return _RecordingConnection(
            self._backend.connect(target, read_only=read_only), self._log
        )

    def __getattr__(self, name: str):
        return getattr(self._backend, name)


@pytest.fixture(
    params=[
        pytest.param("sqlite", id="sqlite"),
        pytest.param("postgres", id="postgres"),
    ]
)
def target(request, tmp_path) -> Iterator[str]:
    if request.param == "sqlite":
        yield str(tmp_path / "migrations.db")
    else:
        yield request.getfixturevalue("postgres_dsn")


def test_second_open_emits_no_ddl(target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    first = JanusStore(target)
    try:
        assert first.schema_version == LATEST_VERSION
    finally:
        first.close()

    recorded: list[str] = []
    import janus.memory.store as store_module

    real_resolve = store_module.resolve_backend

    def recording_resolve(dsn: str):
        return _RecordingBackend(real_resolve(dsn), recorded)

    monkeypatch.setattr(store_module, "resolve_backend", recording_resolve)
    second = JanusStore(target)
    try:
        assert second.schema_version == LATEST_VERSION
    finally:
        second.close()

    assert recorded, "the recording backend captured no SQL on the second open"
    assert any("schema_migrations" in sql for sql in recorded)
    assert [sql for sql in recorded if _is_ddl(sql)] == []
