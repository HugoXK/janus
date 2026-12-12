"""#816: a cross-caller approval list and a decide that writes back to the owner.

Each caller owns ``callers/<id>/janus.db``, so ``janus mcp approvals`` only ever
sees the store the current token points at. These tests pin the human entry
point: a read-only list across every store, and one decision written back into
the store that owns the approval, with the separation-of-duties refusal made
visible to the person doing it.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.mcp.auth import ApprovalLedger, AuditLedger
from janus.memory.store import open_store
from janus.team import add_caller, init_workspace

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
runner = CliRunner()
PROJECTION = {"id", "caller_id", "tool", "argument_hash", "expires_at", "store"}


def _workspace(tmp_path: Path) -> Path:
    init_workspace(tmp_path, now=T0)
    return tmp_path


def _store(home: Path, caller: str) -> Path:
    return home / "callers" / caller / "janus.db"


def _approval(home: Path, caller: str, *, decision: str = "pending") -> str:
    add_caller(home, caller, now=T0)
    store = open_store(str(_store(home, caller)))
    try:
        ledger = ApprovalLedger(store)
        row = ledger.create(
            caller_id=caller,
            tool="janus_portfolio_write",
            argument_hash="a" * 64,
            now=T0,
            ttl_seconds=3600,
        )
        if decision != "pending":
            ledger.decide(row.id, decision, "bob", T0)
        return row.id
    finally:
        store.close()


def _team(*args: str) -> "CliRunner.Result":
    return runner.invoke(app, ["team", *args])


def _rows(result) -> list[dict]:
    return json.loads(result.stdout)


def test_the_list_projects_pending_rows_across_stores_with_six_keys(
    tmp_path: Path,
) -> None:
    home = _workspace(tmp_path)
    _approval(home, "carol", decision="approved")
    pending = _approval(home, "alice")

    result = _team("approvals", "--home", str(home), "--json")

    assert result.exit_code == 0, result.output
    rows = _rows(result)
    assert [row["id"] for row in rows] == [pending]
    assert set(rows[0]) == PROJECTION
    assert rows[0]["store"] == "callers/alice/janus.db"


def test_decide_writes_the_row_and_an_audit_entry_into_the_owners_store(
    tmp_path: Path,
) -> None:
    home = _workspace(tmp_path)
    approval_id = _approval(home, "alice")
    add_caller(home, "erin", now=T0)
    _store(home, "erin").write_bytes(b"")

    result = _team(
        "decide", approval_id, "--approve", "--by", "bob", "--home", str(home)
    )

    assert result.exit_code == 0, result.output
    store = open_store(str(_store(home, "alice")), read_only=True)
    try:
        row = ApprovalLedger(store).get(approval_id)
    finally:
        store.close()
    assert (row.decision, row.decided_by) == ("approved", "bob")
    assert row.decided_at is not None

    audit = runner.invoke(app, ["mcp", "audit", "--db", str(_store(home, "alice")), "--json"])
    assert audit.exit_code == 0, audit.output
    entry = next(r for r in _rows(audit) if r["approval_id"] == approval_id)
    assert entry["decision"] == "approved"
    assert entry["detail"].endswith("decided by bob")


def test_a_self_approval_is_refused_and_the_row_stays_pending(tmp_path: Path) -> None:
    home = _workspace(tmp_path)
    approval_id = _approval(home, "alice")

    result = _team(
        "decide", approval_id, "--approve", "--by", "alice", "--home", str(home)
    )

    assert result.exit_code == 2
    assert "self_approval_refused" in result.stderr
    store = open_store(str(_store(home, "alice")), read_only=True)
    try:
        assert ApprovalLedger(store).get(approval_id).decision == "pending"
    finally:
        store.close()


def test_the_documented_override_records_itself_in_the_audit_detail(
    tmp_path: Path,
) -> None:
    home = _workspace(tmp_path)
    approval_id = _approval(home, "alice")

    result = _team(
        "decide",
        approval_id,
        "--approve",
        "--by",
        "alice",
        "--allow-self-approval",
        "--home",
        str(home),
    )

    assert result.exit_code == 0, result.output
    store = open_store(str(_store(home, "alice")))
    try:
        assert ApprovalLedger(store).get(approval_id).decision == "approved"
        entry = next(
            row
            for row in AuditLedger(store).query()
            if row["approval_id"] == approval_id
        )
    finally:
        store.close()
    assert "self_approval_override" in entry["detail"]


def test_a_caller_without_a_store_is_named_and_not_created(tmp_path: Path) -> None:
    home = _workspace(tmp_path)
    add_caller(home, "dave", now=T0)
    add_caller(home, "erin", now=T0)
    _store(home, "erin").write_bytes(b"")

    result = _team("approvals", "--home", str(home), "--json")

    assert result.exit_code == 0, result.output
    assert "store_missing dave" in result.stderr
    assert "store_unreadable erin" in result.stderr
    assert _rows(result) == []
    assert not _store(home, "dave").exists()


def test_as_of_reads_a_later_decision_as_pending(tmp_path: Path) -> None:
    home = _workspace(tmp_path)
    approval_id = _approval(home, "alice")
    store = open_store(str(_store(home, "alice")))
    try:
        ApprovalLedger(store).decide(
            approval_id, "approved", "bob", T0 + timedelta(minutes=1)
        )
    finally:
        store.close()

    before = _team(
        "approvals",
        "--home",
        str(home),
        "--json",
        "--as-of",
        (T0 + timedelta(seconds=30)).isoformat(),
    )
    after = _team("approvals", "--home", str(home), "--json")

    assert before.exit_code == 0, before.output
    assert [row["id"] for row in _rows(before)] == [approval_id]
    assert set(_rows(before)[0]) == PROJECTION
    assert _rows(after) == []


@pytest.mark.parametrize("decision_flag", ["--approve", "--deny"])
def test_both_decisions_are_accepted(tmp_path: Path, decision_flag: str) -> None:
    home = _workspace(tmp_path)
    approval_id = _approval(home, "alice")

    result = _team(
        "decide", approval_id, decision_flag, "--by", "bob", "--home", str(home)
    )

    assert result.exit_code == 0, result.output


def test_an_unreadable_store_is_named_and_spares_a_healthy_sibling(
    tmp_path: Path,
) -> None:
    """A store left mode 000 fails in the constructor, before the query's handler.

    Review 6310419588: ``_ReadOnlyStore`` connects in ``__init__``, so
    ``chmod 000`` raised there and took the whole listing with it — no note, no
    rows, a traceback. The listing must name that store and still read the
    sibling that is healthy.
    """

    home = _workspace(tmp_path)
    healthy = _approval(home, "bob")
    broken = _store(home, "alice")
    _approval(home, "alice")
    original = broken.stat().st_mode
    try:
        os.chmod(broken, 0o000)
        result = _team("approvals", "--home", str(home), "--json")
    finally:
        os.chmod(broken, original)

    assert result.exit_code == 0, result.output
    assert "store_unreadable alice callers/alice/janus.db" in result.stderr
    assert [row["id"] for row in _rows(result)] == [healthy]
