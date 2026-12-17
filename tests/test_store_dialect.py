"""The store's SQL and row translation on a non-SQLite dialect (#872)."""

from __future__ import annotations

import ast
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.memory.backends import name_row_factory
from janus.memory.backends.postgres import PostgresBackend
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore, SqlTranslationError, _translate_qmark, open_store

ROOT = Path(__file__).resolve().parent.parent
COLUMNS = (
    "id",
    "entity_id",
    "kind",
    "source",
    "published_at",
    "observed_at",
    "valid_from",
    "valid_to",
    "value",
    "unit",
    "confidence",
    "raw_hash",
    "raw_uri",
    "snapshot_id",
)


class _FakeCursor:
    def __init__(self, description=None, rows=None, rowcount=0) -> None:
        self.description = description
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def fetchmany(self, size: int = 1):
        rows, self._rows = self._rows[:size], self._rows[size:]
        return rows

    def __iter__(self):
        return iter(self.fetchall())


class _FakeFormatConnection:
    """DB-API connection that only accepts ``%s`` and returns plain tuples."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, object]] = []
        self.rows: dict[str, tuple] = {}

    def _check(self, sql: str) -> None:
        if "?" in sql:
            raise AssertionError(f"qmark placeholder leaked to format connection: {sql}")
        if "INSERT OR " in " ".join(sql.upper().split()):
            raise AssertionError(f"SQLite-only INSERT OR reached format connection: {sql}")
        self.statements.append((sql, None))

    def _insert(self, sql: str, rows: list[tuple]) -> _FakeCursor:
        upsert = "ON CONFLICT (ID) DO UPDATE SET" in " ".join(sql.upper().split())
        for row in rows:
            if row[0] in self.rows and not upsert:
                raise AssertionError("duplicate key without an ON CONFLICT upsert")
            self.rows[row[0]] = tuple(row)
        return _FakeCursor(None, [], len(rows))

    def execute(self, sql: str, params=None) -> _FakeCursor:
        self._check(sql)
        self.statements[-1] = (sql, params)
        upper = " ".join(sql.split()).upper()
        if upper.startswith("SELECT * FROM OBSERVATION"):
            description = [(name,) for name in COLUMNS]
            if "WHERE ID = %S" in upper:
                row = self.rows.get(params[0])
                rows = [row] if row else []
            else:
                rows = [self.rows[key] for key in sorted(self.rows)]
            return _FakeCursor(description, rows, len(rows))
        if upper.startswith("SELECT 1 FROM ENCRYPTION_KEY"):
            return _FakeCursor(None, [], 0)
        if upper.startswith("INSERT INTO OBSERVATION"):
            self.statements[-1] = (sql, params)
            return self._insert(sql, [params])
        raise AssertionError(f"unexpected statement on the fake connection: {sql}")

    def executemany(self, sql: str, seq_of_params) -> _FakeCursor:
        self._check(sql)
        rows = list(seq_of_params)
        self.statements[-1] = (sql, rows)
        if "INSERT INTO OBSERVATION" not in " ".join(sql.upper().split()):
            raise AssertionError(f"unexpected executemany on the fake connection: {sql}")
        return self._insert(sql, rows)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeFormatBackend:
    name = "fake-format"
    paramstyle = "format"

    def __init__(self) -> None:
        self.connection = _FakeFormatConnection()
        self.upsert_calls: list[tuple[str, tuple[str, ...]]] = []

    def normalize(self, dsn: str) -> str:
        return dsn

    def connect(self, target: str, *, read_only: bool = False):
        return self.connection

    def upsert_clause(self, conflict: str, columns) -> str:
        self.upsert_calls.append((conflict, tuple(columns)))
        updates = ", ".join(f"{c} = excluded.{c}" for c in columns if c != conflict)
        return f"ON CONFLICT ({conflict}) DO UPDATE SET {updates}"


def _open_fake(monkeypatch):
    import janus.memory.store as store_module

    fake = _FakeFormatBackend()
    monkeypatch.setattr(store_module, "resolve_backend", lambda dsn: fake)
    monkeypatch.setattr(JanusStore, "init_schema", lambda self: None)
    return open_store("fake-format://main"), fake


def _observation(obs_id: str = "obs-1", value: float = 1.0) -> Observation:
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.price,
        source="test",
        published_at=stamp,
        observed_at=stamp,
        value={"close": value},
        raw_hash=obs_id,
    )


def test_qmark_sql_reaches_a_format_connection(monkeypatch) -> None:
    store, fake = _open_fake(monkeypatch)
    store.insert_observation(_observation())

    inserts = [sql for sql, _ in fake.connection.statements if "insert into observation" in sql.lower()]
    assert inserts
    assert all("%s" in sql for sql in inserts)
    assert all("?" not in sql for sql in inserts)


def test_rows_are_indexable_by_name_and_position(monkeypatch) -> None:
    store, _fake = _open_fake(monkeypatch)
    store.insert_observation(_observation("a", 1.0))
    store.insert_observation(_observation("b", 2.0))

    rows = store.connection.execute("SELECT * FROM observation ORDER BY id").fetchall()

    assert len(rows) == 2
    for row in rows:
        assert row["id"] == row[0]
        assert row["entity_id"] == row[1]
        assert row.keys()[0] == "id"


def test_upsert_replaces_one_row(monkeypatch) -> None:
    sqlite_store = open_store(":memory:")
    for value in (1.0, 2.0):
        sqlite_store.insert_observation(_observation("dup", value))
    assert sqlite_store.connection.execute(
        "SELECT COUNT(*) FROM observation"
    ).fetchone()[0] == 1
    sqlite_row = sqlite_store.get_observation("dup")
    assert sqlite_row is not None and sqlite_row.value == {"close": 2.0}
    sqlite_store.close()

    store, fake = _open_fake(monkeypatch)
    for value in (1.0, 2.0):
        store.insert_observation(_observation("dup", value))

    assert len(fake.connection.rows) == 1
    row = store.get_observation("dup")
    assert row is not None and row.value == {"close": 2.0}
    assert fake.upsert_calls == [("id", COLUMNS)]


def test_store_module_imports_no_sqlite_row_type() -> None:
    source = (ROOT / "core/janus/memory/store.py").read_text(encoding="utf-8")
    assert "sqlite3.Row" not in source
    assert "insert or replace" not in source.lower()
    assert "insert or ignore" not in source.lower()
    tree = ast.parse(source)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "sqlite3" not in imported


def test_postgres_backend_declares_format_and_row_factory(monkeypatch) -> None:
    class _Conn:
        row_factory = None

    def _connect(dsn: str):
        return _Conn()

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=_connect))
    backend = PostgresBackend()

    assert backend.paramstyle == "format"
    connection = backend.connect("postgresql://host/db")
    assert connection.row_factory is name_row_factory
    class _Column:
        def __init__(self, name: str) -> None:
            self.name = name

        def __getitem__(self, index: int):
            return (self.name, None)[index]

    cursor = types.SimpleNamespace(description=[_Column("id"), _Column("entity_id")])
    row = connection.row_factory(cursor)(("obs-1", "ACME"))
    assert row["id"] == row[0] == "obs-1"
    assert row["entity_id"] == row[1] == "ACME"


def test_untranslatable_sql_fails_loudly_with_its_head(monkeypatch) -> None:
    store, _fake = _open_fake(monkeypatch)
    broken = "SELECT ? FROM t WHERE name = 'unterminated " + "x" * 80

    with pytest.raises(SqlTranslationError) as caught:
        store.connection.execute(broken)

    assert caught.value.code == "sql_translate_failed"
    assert caught.value.statement == broken[:80]
    assert broken[:80] in str(caught.value)


def test_question_mark_in_a_literal_is_not_translated() -> None:
    assert _translate_qmark("SELECT '?' AS q, ? FROM t") == "SELECT '?' AS q, %s FROM t"
