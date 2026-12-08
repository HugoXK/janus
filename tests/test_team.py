from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.team import (
    TeamError,
    add_caller,
    init_workspace,
    list_callers,
    verify_workspace,
    write_json,
)

NOW = datetime(2026, 2, 2, 12, 0, tzinfo=timezone.utc)


def test_init_is_idempotent_and_creates_a_marker(tmp_path: Path) -> None:
    first = init_workspace(tmp_path, name="research", now=NOW)
    second = init_workspace(tmp_path, name="ignored", now=NOW)

    assert first == second
    assert first["spec_version"] == "janus-team/1"
    assert first["name"] == "research"
    marker = tmp_path / "workspace.json"
    assert json.loads(marker.read_text())["workspace_id"] == first["workspace_id"]


def test_two_callers_each_own_a_store(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    alice = add_caller(tmp_path, "alice", now=NOW)
    bob = add_caller(tmp_path, "bob", now=NOW)

    assert alice["store"] != bob["store"]
    assert alice["store"].endswith("callers/alice/janus.db")
    assert bob["store"].endswith("callers/bob/janus.db")
    report = verify_workspace(tmp_path)
    assert report["ok"] is True
    assert report["problems"] == []
    assert [row["caller_id"] for row in report["callers"]] == ["alice", "bob"]


def test_a_colliding_spelling_is_refused_not_merged(tmp_path: Path) -> None:
    add_caller(tmp_path, "Alice", now=NOW)

    with pytest.raises(TeamError) as excinfo:
        add_caller(tmp_path, "alice", now=NOW)

    assert excinfo.value.code == "caller_id_collision"


def test_a_symlinked_store_is_reported_as_shared(tmp_path: Path) -> None:
    add_caller(tmp_path, "alice", now=NOW)
    add_caller(tmp_path, "bob", now=NOW)
    shared = tmp_path / "janus.db"
    shared.write_bytes(b"")
    (tmp_path / "callers" / "alice" / "janus.db").symlink_to(shared)

    report = verify_workspace(tmp_path)

    assert report["ok"] is False
    assert any("shared store" in problem for problem in report["problems"])


def test_list_refuses_a_directory_without_metadata(tmp_path: Path) -> None:
    init_workspace(tmp_path, now=NOW)
    (tmp_path / "callers" / "ghost").mkdir(parents=True)

    with pytest.raises(TeamError, match="has no caller.json"):
        list_callers(tmp_path)


def test_write_json_is_owner_only(tmp_path: Path) -> None:
    target = write_json(tmp_path / "payload.json", {"ok": True})

    assert json.loads(target.read_text()) == {"ok": True}
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_cli_initialises_lists_and_verifies_a_workspace(tmp_path: Path) -> None:
    runner = CliRunner()
    home = tmp_path / "workspace"

    assert runner.invoke(app, ["team", "init", "--home", str(home)]).exit_code == 0
    assert (
        runner.invoke(
            app, ["team", "add-caller", "alice", "--home", str(home)]
        ).exit_code
        == 0
    )
    listed = runner.invoke(app, ["team", "list", "--home", str(home), "--json"])
    assert listed.exit_code == 0
    assert json.loads(listed.output)["callers"][0]["caller_id"] == "alice"
    verified = runner.invoke(app, ["team", "verify", "--home", str(home), "--json"])
    assert verified.exit_code == 0
    assert json.loads(verified.output)["ok"] is True
