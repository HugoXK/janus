"""Read-only audit of stored entity ids outside the charset (#927)."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from janus.cli import app
from janus.memory.entities import ENTITY_ID_PATTERN, audit_entity_ids
from janus.memory.store import JanusStore

runner = CliRunner()


def _insert(store: JanusStore, table: str, columns: str, values: tuple) -> None:
    marks = ", ".join("?" for _ in values)
    store.connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", values
    )


def _observation(store: JanusStore, row_id: str, entity_id: str) -> None:
    _insert(
        store,
        "observation",
        "id, entity_id, kind, source, published_at, observed_at, value, confidence, raw_hash",
        (
            row_id,
            entity_id,
            "news",
            "test",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
            "{}",
            1.0,
            "h",
        ),
    )


def _thesis(store: JanusStore, row_id: str, entity_id: str) -> None:
    _insert(
        store,
        "thesis",
        "id, entity_id, horizon, statement, status, created_at, as_of",
        (
            row_id,
            entity_id,
            "1y",
            "s",
            "active",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )


def _violating_store() -> JanusStore:
    store = JanusStore(":memory:")
    _observation(store, "o1", "NVDA")
    _observation(store, "o2", "^GSPC")
    _observation(store, "o3", "BAD/ID")
    _observation(store, "o4", "")
    _observation(store, "o5", "A" * 65)
    _observation(store, "o6", "BRK/B")
    _observation(store, "o7", "ZZZ")
    _thesis(store, "t1", "ACME")
    _thesis(store, "t2", "BAD/ID")
    _thesis(store, "t3", "-ABC")
    _thesis(store, "t4", " NVDA")
    store.connection.execute(
        "CREATE TABLE audit_probe (entity_id INTEGER, note TEXT)"
    )
    store.connection.execute(
        "INSERT INTO audit_probe (entity_id, note) VALUES (NULL, 'x')"
    )
    store.connection.execute(
        "INSERT INTO audit_probe (entity_id, note) VALUES (123, 'y')"
    )
    store.connection.execute(
        "INSERT INTO audit_probe (entity_id, note) VALUES ('OK', 'z')"
    )
    store.connection.execute("CREATE TABLE audit_note (body TEXT)")
    store.connection.execute("INSERT INTO audit_note (body) VALUES ('BAD/ID')")
    return store


def _table_snapshot(store: JanusStore) -> dict[str, list[tuple]]:
    names = [
        row[0]
        for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        name: store.connection.execute(
            f'SELECT * FROM "{name}" ORDER BY rowid'
        ).fetchall()
        for name in names
    }


def test_audit_counts_samples_and_discovery() -> None:
    store = _violating_store()
    report = audit_entity_ids(store)

    assert report["pattern"] == ENTITY_ID_PATTERN
    by_table = {entry["table"]: entry for entry in report["tables"]}
    # Dynamic discovery: the test-only table is found, audit_note is not, and
    # schema tables with an entity_id column are reported in name order.
    assert {"audit_probe", "observation", "thesis"} <= set(by_table)
    assert "audit_note" not in by_table
    assert [entry["table"] for entry in report["tables"]] == sorted(by_table)
    for name, entry in by_table.items():
        if name not in {"audit_probe", "observation", "thesis"}:
            assert entry["rows"] == 0
            assert entry["nonconforming"] == 0
            assert entry["samples"] == []

    observation = by_table["observation"]
    assert observation["rows"] == 7
    assert observation["nonconforming"] == 5
    assert observation["samples"] == sorted(
        ["", "^GSPC", "BAD/ID", "BRK/B", "A" * 65]
    )[:5]

    thesis = by_table["thesis"]
    assert thesis["rows"] == 4
    assert thesis["nonconforming"] == 3
    assert thesis["samples"] == sorted(["BAD/ID", "-ABC", " NVDA"])

    probe = by_table["audit_probe"]
    assert probe["rows"] == 3
    assert probe["nonconforming"] == 2
    assert probe["samples"] == ["123", "None"]

    assert report["total_rows"] == 14
    assert report["total_nonconforming"] == 10


def test_audit_is_read_only_and_byte_stable() -> None:
    store = _violating_store()
    before = _table_snapshot(store)
    first = json.dumps(audit_entity_ids(store), indent=2, sort_keys=True)
    second = json.dumps(audit_entity_ids(store), indent=2, sort_keys=True)
    assert first == second
    assert _table_snapshot(store) == before


def test_audit_empty_store_exits_zero(tmp_path) -> None:
    db = tmp_path / "empty.db"
    JanusStore(str(db)).connection.execute("SELECT 1")
    result = runner.invoke(app, ["entity", "audit-ids", "--db", str(db)])
    assert result.exit_code == 0
    assert "nonconforming=0" in result.output
    json_result = runner.invoke(
        app, ["entity", "audit-ids", "--db", str(db), "--json"]
    )
    assert json_result.exit_code == 0
    payload = json.loads(json_result.output)
    assert payload["total_nonconforming"] == 0


def test_audit_cli_strict_and_json(tmp_path) -> None:
    db = tmp_path / "audit.db"
    store = JanusStore(str(db))
    _observation(store, "o1", "NVDA")
    _observation(store, "o2", "BAD/ID")
    _observation(store, "o3", "^GSPC")
    store.connection.commit()

    default = runner.invoke(app, ["entity", "audit-ids", "--db", str(db)])
    assert default.exit_code == 0
    assert "observation rows=3 nonconforming=2" in default.output
    assert "total rows=3 nonconforming=2" in default.output

    strict = runner.invoke(
        app, ["entity", "audit-ids", "--db", str(db), "--strict"]
    )
    assert strict.exit_code == 3
    assert "total rows=3 nonconforming=2" in strict.output

    first = runner.invoke(
        app, ["entity", "audit-ids", "--db", str(db), "--json"]
    )
    second = runner.invoke(
        app, ["entity", "audit-ids", "--db", str(db), "--json"]
    )
    assert first.exit_code == 0
    assert first.output == second.output
    payload = json.loads(first.output)
    assert payload["total_nonconforming"] == 2
    assert set(payload) == {
        "pattern",
        "tables",
        "total_rows",
        "total_nonconforming",
    }
