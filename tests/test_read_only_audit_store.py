"""Read-only audit commands must not create, migrate or write the store (#964)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.memory.audit import AuditChain
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

COMMANDS = {
    "audit-verify": ["audit", "verify"],
    "entity-audit-ids": ["entity", "audit-ids"],
    "license-audit": ["license", "audit"],
}
runner = CliRunner()


def _invoke(name: str, path: Path, *extra: str):
    return runner.invoke(app, [*COMMANDS[name], "--db", str(path), *extra])


def _text(result) -> str:
    try:
        return result.output + result.stderr
    except (ValueError, AttributeError):  # pragma: no cover - very old Click
        return result.output


def _sidecars(path: Path) -> list[Path]:
    return [
        Path(str(path) + suffix)
        for suffix in ("-wal", "-shm")
        if Path(str(path) + suffix).exists()
    ]


def _seed_writer(store: JanusStore) -> None:
    """Rows visible to all three audit commands, kept in the writer's WAL."""

    thesis = ThesisTracker(store).create(
        entity_id="ACME", statement="holds", horizon="1M", as_of=T0
    )
    PredictionLedger(store).record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=T0,
        model_version="baseline-0.1",
        features_hash="fh-1",
        probability=0.7,
    )
    AuditChain(store).append(
        "license_refusal", "src-1", {"reason": "license_posture_unknown"}
    )
    store.connection.execute(
        "INSERT INTO observation (id, entity_id, kind, source, published_at, "
        "observed_at, value, confidence, raw_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ob-bad",
            "BAD/ID",
            "news",
            "test",
            T0.isoformat(),
            T0.isoformat(),
            "{}",
            1.0,
            "h",
        ),
    )
    store.connection.commit()


def _seed(tmp_path: Path) -> Path:
    path = tmp_path / "janus.db"
    store = JanusStore(str(path))
    try:
        _seed_writer(store)
    finally:
        store.close()
    return path


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_valid_store_keeps_text_and_json_output(tmp_path: Path, name: str) -> None:
    path = _seed(tmp_path)
    before = path.read_bytes()

    text = _invoke(name, path)
    assert text.exit_code == 0, _text(text)
    if name == "audit-verify":
        assert "audit chain OK" in text.output
    elif name == "entity-audit-ids":
        assert "BAD/ID" in text.output
        assert "nonconforming=" in text.output
    else:
        assert "license_refusal" in text.output

    payload = _invoke(name, path, "--json")
    assert payload.exit_code == 0, _text(payload)
    decoded = json.loads(payload.output)
    if name == "audit-verify":
        assert decoded["status"] == "ok"
        assert decoded["count"] >= 1
    elif name == "entity-audit-ids":
        by_table = {item["table"]: item for item in decoded["tables"]}
        assert by_table["observation"]["nonconforming"] >= 1
        assert decoded["total_nonconforming"] >= 1
    else:
        assert [item["kind"] for item in decoded] == ["license_refusal"]

    assert path.read_bytes() == before


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_missing_store_is_refused_and_creates_nothing(
    tmp_path: Path, name: str
) -> None:
    missing = tmp_path / "absent.db"
    result = _invoke(name, missing)
    assert result.exit_code == 1
    text = _text(result)
    assert "error [store_unavailable]: cannot open store: no store at" in text
    assert "Traceback" not in text
    assert not missing.exists()
    assert _sidecars(missing) == []


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_store_behind_schema_is_refused_without_migrating(
    tmp_path: Path, name: str
) -> None:
    path = _seed(tmp_path)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "DELETE FROM schema_migrations "
            "WHERE version = (SELECT MAX(version) FROM schema_migrations)"
        )
        connection.commit()
        versions_before = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
        user_version_before = connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()
    before = path.read_bytes()

    result = _invoke(name, path)
    assert result.exit_code == 1
    text = _text(result)
    assert "error [store_unavailable]" in text
    assert "janus schema migrate" in text
    assert "Traceback" not in text
    assert path.read_bytes() == before
    connection = sqlite3.connect(str(path))
    try:
        versions_after = [
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
        user_version_after = connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()
    assert versions_after == versions_before
    assert user_version_after == user_version_before


@pytest.mark.parametrize("name", sorted(COMMANDS))
@pytest.mark.parametrize("kind", ["empty", "foreign"])
def test_empty_or_foreign_file_is_refused_and_untouched(
    tmp_path: Path, name: str, kind: str
) -> None:
    path = tmp_path / f"{kind}.db"
    if kind == "empty":
        path.write_bytes(b"")
        expected = "error [store_unavailable]"
    else:
        connection = sqlite3.connect(str(path))
        try:
            connection.execute("CREATE TABLE notes (body TEXT NOT NULL)")
            connection.execute("INSERT INTO notes (body) VALUES ('keep me')")
            connection.commit()
        finally:
            connection.close()
        expected = "not a Janus store"
    before = path.read_bytes()

    result = _invoke(name, path)
    assert result.exit_code == 1
    text = _text(result)
    assert "error [store_unavailable]" in text
    assert expected in text
    assert "Traceback" not in text
    assert path.read_bytes() == before
    assert _sidecars(path) == []
    if kind == "foreign":
        connection = sqlite3.connect(str(path))
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            assert connection.execute("SELECT body FROM notes").fetchone() == (
                "keep me",
            )
        finally:
            connection.close()
        assert tables == {"notes"}


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_live_writer_rows_in_wal_are_readable(tmp_path: Path, name: str) -> None:
    path = tmp_path / "live.db"
    store = JanusStore(str(path))
    try:
        _seed_writer(store)
        wal = Path(str(path) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0
        before = path.read_bytes()

        result = _invoke(name, path, "--json")
        assert result.exit_code == 0, _text(result)
        decoded = json.loads(result.output)
        if name == "audit-verify":
            assert decoded["status"] == "ok"
            assert decoded["count"] >= 2
        elif name == "entity-audit-ids":
            by_table = {item["table"]: item for item in decoded["tables"]}
            assert by_table["observation"]["nonconforming"] >= 1
        else:
            assert [item["kind"] for item in decoded] == ["license_refusal"]

        assert path.read_bytes() == before
        assert store.connection.execute("SELECT 1").fetchone()[0] == 1
    finally:
        store.close()
