from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest

from typer.testing import CliRunner

from janus.cli import app
from janus.mcp.auth import AuditLedger
from janus.memory.store import open_store
from janus.team import add_caller, init_workspace
from janus.team_export import (
    AUDIT_SPEC_VERSION,
    NO_AUDIT_TABLE,
    STORE_UNREADABLE,
    _project,
    export_audit,
)

NOW = datetime(2026, 2, 2, 12, 0, tzinfo=timezone.utc)
ROW_KEYS = {
    "caller_id",
    "tool",
    "argument_hash",
    "approval_id",
    "decision",
    "recorded_at",
    "store",
    "seq",
}


def _seed(home: Path, caller_id: str, decisions: list[str]) -> dict:
    caller = add_caller(home, caller_id, now=NOW)
    store = open_store(caller["store"])
    ledger = AuditLedger(store)
    for position, decision in enumerate(decisions):
        ledger.append(
            recorded_at=NOW.replace(minute=position),
            caller_id=caller_id,
            tool=f"write_{position}",
            decision=decision,
            argument_hash=f"hash-{position}",
            approval_id=f"apv-{position}",
        )
    store.close()
    return caller


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _export(home: Path, *extra: str):
    return CliRunner().invoke(
        app, ["team", "audit", "export", "--home", str(home), *extra]
    )


def test_export_names_the_manifest_and_row_keys(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    _seed(tmp_path, "alice", ["allowed", "approved"])
    out = tmp_path / "audit.json"

    result = _export(tmp_path, "--out", str(out))

    assert result.exit_code == 0, result.output
    manifest = json.loads(out.read_text())
    assert manifest["spec_version"] == AUDIT_SPEC_VERSION
    assert manifest["workspace_id"]
    assert manifest["as_of"] is None
    assert manifest["incomplete"] is False
    assert manifest["pruned_total"] == 0
    assert len(manifest["rows"]) == 2
    assert set(manifest["rows"][0]) == ROW_KEYS


def test_every_row_is_exported_exactly_once(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    for caller_id, decisions in (
        ("alice", ["allowed", "approved"]),
        ("bob", ["denied", "executed"]),
        ("carol", ["allowed", "denied"]),
    ):
        _seed(tmp_path, caller_id, decisions)

    rows = export_audit(tmp_path)["rows"]

    assert len(rows) == 6
    assert len({(row["store"], row["seq"]) for row in rows}) == 6
    assert [row["caller_id"] for row in rows] == ["alice", "alice", "bob", "bob", "carol", "carol"]


def test_the_same_as_of_twice_writes_the_same_bytes(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    _seed(tmp_path, "alice", ["allowed", "approved"])
    _seed(tmp_path, "bob", ["denied"])
    first, second = tmp_path / "a.json", tmp_path / "b.json"

    for target in (first, second):
        result = _export(tmp_path, "--as-of", NOW.isoformat(), "--out", str(target))
        assert result.exit_code == 0, result.output

    assert _digest(first) == _digest(second)


def test_a_pruned_window_is_reported_as_incomplete(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    caller = _seed(tmp_path, "alice", ["allowed", "approved"])
    with sqlite3.connect(caller["store"]) as connection:
        connection.execute(
            "UPDATE mcp_audit_meta SET value = '4' WHERE key = 'pruned_total'"
        )
    out = tmp_path / "audit.json"

    result = _export(tmp_path, "--out", str(out))

    assert result.exit_code == 0, result.output
    manifest = json.loads(out.read_text())
    assert manifest["incomplete"] is True
    assert manifest["pruned_total"] == 4
    assert "incomplete: pruned=4" in result.output


def test_a_caller_without_an_audit_table_is_named_not_skipped(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    metadata_only = add_caller(tmp_path, "alice", now=NOW)
    bob = add_caller(tmp_path, "bob", now=NOW)
    with sqlite3.connect(bob["store"]) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")

    manifest = export_audit(tmp_path)

    assert [row["status"] for row in manifest["stores"]] == [NO_AUDIT_TABLE] * 2
    assert manifest["rows"] == []
    # A caller whose trail is not on disk makes the export incomplete; it must
    # not read as a complete trail that happens to be short (review B1).
    assert manifest["missing_stores"] == 2
    assert manifest["incomplete"] is True
    assert not Path(metadata_only["store"]).exists()


def test_a_missing_store_alone_makes_the_export_incomplete(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    _seed(tmp_path, "alice", ["allowed"])
    add_caller(tmp_path, "bob", now=NOW)

    manifest = export_audit(tmp_path)

    assert len(manifest["rows"]) == 1
    assert manifest["incomplete"] is True
    assert manifest["missing_stores"] == 1
    assert [row["status"] for row in manifest["stores"]] == ["ok", NO_AUDIT_TABLE]


def test_an_as_of_export_over_reports_pruning_never_under(tmp_path: Path) -> None:
    # ``pruned_total`` is the store's current counter, not the count at the cut,
    # so an as-of export can claim pruning that postdates it. That direction is
    # the safe one; the manifest says so instead of pretending precision (B2).
    init_workspace(tmp_path, now=NOW)
    caller = _seed(tmp_path, "alice", ["allowed"])
    with sqlite3.connect(caller["store"]) as connection:
        connection.execute(
            "UPDATE mcp_audit_meta SET value = '2' WHERE key = 'pruned_total'"
        )

    manifest = export_audit(tmp_path, as_of=NOW.replace(year=2020))

    assert manifest["rows"] == []
    assert manifest["incomplete"] is True
    assert manifest["pruned_total"] == 2


def test_the_export_does_not_disclose_absolute_paths(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    _seed(tmp_path, "alice", ["allowed"])
    out = tmp_path / "audit.json"

    result = _export(tmp_path, "--out", str(out))

    assert result.exit_code == 0, result.output
    text = out.read_text()
    assert str(tmp_path) not in text
    assert json.loads(text)["rows"][0]["store"] == "callers/alice/janus.db"


def test_rows_are_ordered_by_instant_not_by_offset_string(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    caller = add_caller(tmp_path, "alice", now=NOW)
    open_store(caller["store"]).close()
    with sqlite3.connect(caller["store"]) as connection:
        for recorded_at, tool in (
            ("2026-02-02T12:00:00+05:00", "early_utc"),
            ("2026-02-02T07:30:00+00:00", "late_utc"),
        ):
            connection.execute(
                "INSERT INTO mcp_audit (recorded_at, caller_id, tool, decision) "
                "VALUES (?, 'alice', ?, 'allowed')",
                (recorded_at, tool),
            )

    rows = export_audit(tmp_path)["rows"]

    # 12:00+05:00 is 07:00Z, so it sorts before 07:30Z even though its string
    # is larger (review F1).
    assert [row["tool"] for row in rows] == ["early_utc", "late_utc"]


def test_export_reads_only_and_bounds_rows_by_as_of(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    alice = _seed(tmp_path, "alice", ["allowed", "approved"])
    bob = _seed(tmp_path, "bob", ["denied"])
    stores = [alice["store"], bob["store"]]
    before = [_digest(Path(store)) for store in stores]

    manifest = export_audit(tmp_path, as_of=NOW)

    assert [row["decision"] for row in manifest["rows"]] == ["allowed", "denied"]
    assert [_digest(Path(store)) for store in stores] == before


def test_a_missing_workspace_is_refused(tmp_path: Path) -> None:
    result = _export(tmp_path / "absent")

    assert result.exit_code == 1
    assert "workspace.json does not exist" in result.output


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _healthy(manifest: dict, caller_id: str) -> list[dict]:
    return [row for row in manifest["rows"] if row["caller_id"] == caller_id]


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="chmod 000 only denies reads to a non-root POSIX user",
)
def test_an_unreadable_caller_store_is_named_and_healthy_rows_survive(
    tmp_path: Path,
) -> None:
    """#842: one unreadable store must not drop every other caller's rows."""

    init_workspace(tmp_path, now=NOW)
    _seed(tmp_path, "alice", ["allowed", "approved"])
    bob = _seed(tmp_path, "bob", ["denied"])
    store = Path(bob["store"])
    readable = export_audit(tmp_path)
    original = _mode(store)
    out = tmp_path / "audit.json"
    try:
        os.chmod(store, 0)
        result = _export(tmp_path, "--out", str(out))
    finally:
        os.chmod(store, original)

    assert _mode(store) == original
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    manifest = json.loads(out.read_text())
    named = {entry["caller_id"]: entry for entry in manifest["stores"]}
    assert named["bob"]["status"] == STORE_UNREADABLE
    assert named["bob"]["rows"] == 0
    assert manifest["unreadable_stores"] == 1
    assert manifest["missing_stores"] == 0
    assert manifest["incomplete"] is True
    # The healthy caller's rows are byte-identical; the unreadable one is
    # named, not silently shortened.
    assert _healthy(manifest, "alice") == _healthy(readable, "alice")
    assert [e for e in manifest["stores"] if e["caller_id"] == "alice"] == [
        e for e in readable["stores"] if e["caller_id"] == "alice"
    ]
    assert "incomplete: pruned=0 missing=0 unreadable=1" in result.output


def test_a_store_that_is_not_sqlite_is_named_unreadable(tmp_path: Path) -> None:
    """#842: connect succeeds on arbitrary bytes; the first read does not."""

    init_workspace(tmp_path, now=NOW)
    _seed(tmp_path, "alice", ["allowed"])
    bob = add_caller(tmp_path, "bob", now=NOW)
    Path(bob["store"]).write_bytes(b"this is not a sqlite database")

    manifest = export_audit(tmp_path)

    named = {entry["caller_id"]: entry for entry in manifest["stores"]}
    assert named["bob"]["status"] == STORE_UNREADABLE
    assert named["bob"]["rows"] == 0
    assert manifest["unreadable_stores"] == 1
    assert manifest["missing_stores"] == 0
    assert manifest["incomplete"] is True
    assert [row["caller_id"] for row in manifest["rows"]] == ["alice"]


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0,
    reason="chmod 000 only denies reads to a non-root POSIX user",
)
def test_a_store_with_an_unreadable_parent_directory_is_unreadable(
    tmp_path: Path,
) -> None:
    """#842 follow-up: stat itself fails when the parent directory is locked."""

    locked = tmp_path / "locked"
    locked.mkdir()
    store = locked / "janus.db"
    sqlite3.connect(store).close()
    os.chmod(locked, 0)
    try:
        projected, pruned, status = _project(store, None, "locked/janus.db")
    finally:
        os.chmod(locked, 0o755)

    assert (projected, pruned, status) == ([], 0, STORE_UNREADABLE)
