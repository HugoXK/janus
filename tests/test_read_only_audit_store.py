"""Read-only audit commands must not create, migrate or write the store (#964)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.audit import AuditChain
from janus.memory.store import JanusStore

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
COMMANDS = {"audit-verify": ["audit", "verify"], "entity-audit-ids": ["entity", "audit-ids"], "license-audit": ["license", "audit"]}
runner = CliRunner()


def _invoke(name, path, *extra):
    return runner.invoke(app, [*COMMANDS[name], "--db", str(path), *extra])


def _text(result):
    return result.output + result.stderr


def _sidecars(path):
    return [Path(str(path) + suffix) for suffix in ("-wal", "-shm") if Path(str(path) + suffix).exists()]


def _schema(path):
    connection = sqlite3.connect(str(path))
    try:
        versions = [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
        return versions, connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


def _seed_writer(store):
    store.connection.execute(
        "INSERT INTO observation (id, entity_id, kind, source, published_at, observed_at, value, confidence, raw_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ob-bad", "BAD/ID", "news", "test", T0.isoformat(), T0.isoformat(), "{}", 1.0, "h"),
    )
    store.connection.commit()
    AuditChain(store).append("license_refusal", "src-1", {"reason": "license_posture_unknown"})


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_valid_store_reads_wal_text_json_and_keeps_bytes(tmp_path: Path, name: str) -> None:
    path = tmp_path / "janus.db"
    store = JanusStore(str(path))
    try:
        _seed_writer(store)
        wal = Path(str(path) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        before = path.read_bytes()
        text = _invoke(name, path)
        assert text.exit_code == 0, _text(text)
        payload = _invoke(name, path, "--json")
        assert payload.exit_code == 0, _text(payload)
        decoded = json.loads(payload.output)
        if name == "audit-verify":
            assert "audit chain OK" in text.output and decoded["status"] == "ok" and decoded["count"] >= 1
        elif name == "entity-audit-ids":
            assert "BAD/ID" in text.output and "nonconforming=" in text.output
            by_table = {item["table"]: item for item in decoded["tables"]}
            assert by_table["observation"]["nonconforming"] >= 1 and decoded["total_nonconforming"] >= 1
        else:
            assert "license_refusal" in text.output and [item["kind"] for item in decoded] == ["license_refusal"]
        assert path.read_bytes() == before
        assert store.connection.execute("SELECT 1").fetchone()[0] == 1
    finally:
        store.close()


@pytest.mark.parametrize("name", sorted(COMMANDS))
@pytest.mark.parametrize("kind", ["missing", "behind", "empty", "foreign"])
def test_unusable_store_is_refused_without_creating_or_migrating(tmp_path: Path, name: str, kind: str) -> None:
    path = tmp_path / f"{kind}.db"
    expected = "error [store_unavailable]"
    state = None
    if kind == "missing":
        expected = "error [store_unavailable]: cannot open store: no store at"
    elif kind == "behind":
        JanusStore(str(path)).close()
        connection = sqlite3.connect(str(path))
        try:
            connection.execute("DELETE FROM schema_migrations WHERE version = (SELECT MAX(version) FROM schema_migrations)")
            connection.commit()
        finally:
            connection.close()
        state = _schema(path)
        expected = "janus schema migrate"
    elif kind == "empty":
        path.write_bytes(b"")
    else:
        connection = sqlite3.connect(str(path))
        try:
            connection.execute("CREATE TABLE notes (body TEXT NOT NULL)")
            connection.execute("INSERT INTO notes (body) VALUES ('keep me')")
            connection.commit()
        finally:
            connection.close()
        expected = "not a Janus store"
    before = path.read_bytes() if path.exists() else None
    result = _invoke(name, path)
    assert result.exit_code == 1
    text = _text(result)
    assert "error [store_unavailable]" in text and expected in text and "Traceback" not in text
    if kind == "missing":
        assert not path.exists() and _sidecars(path) == []
    else:
        assert path.read_bytes() == before
    if kind == "behind":
        assert _schema(path) == state
    if kind in ("empty", "foreign"):
        assert _sidecars(path) == []
    if kind == "foreign":
        connection = sqlite3.connect(str(path))
        try:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            assert connection.execute("SELECT body FROM notes").fetchone() == ("keep me",)
        finally:
            connection.close()
        assert tables == {"notes"}
