"""CLI UX v2 (#53): the six command groups, stable JSON, and no DSH dependency.

The six groups are ``thesis``, ``forecast``, ``review``, ``persona``,
``features`` and ``beliefbench``. Here only the command layer is pinned: a
help page per group, the JSON key sets of the two list commands against
``tests/golden/``, the empty-store shape of the bare ``features`` command, and
the fact that none of it needs ``dsh``.

Exit codes are documented in ``docs/CLI.md``: 0 success, 1 missing row,
2 bad input, 3 refusal (stale or gated).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind, Prediction, Thesis
from janus.memory.store import JanusStore

runner = CliRunner()
GOLDEN = Path(__file__).resolve().parent / "golden"
REPO_ROOT = Path(__file__).resolve().parents[1]

T0 = datetime(2026, 1, 15, tzinfo=timezone.utc)
SIX_COMMANDS = ("thesis", "forecast", "review", "persona", "features", "beliefbench")


def _seed(path: Path) -> None:
    store = JanusStore(path)
    store.insert_thesis(
        Thesis(
            id="th1",
            entity_id="ACME",
            horizon="1M",
            statement="ACME holds its trend.",
            as_of=T0,
            created_at=T0,
        )
    )
    store.insert_prediction(
        Prediction(
            id="pr1",
            thesis_id="th1",
            target="direction",
            horizon="1M",
            probability=0.7,
            model_version="baseline-0.1",
            features_hash="fh-1",
            as_of=T0,
            created_at=T0,
        )
    )
    store.close()


def _seed_second(path: Path) -> None:
    """A second thesis and forecast, so list assertions see more than one row."""

    store = JanusStore(path)
    store.insert_thesis(
        Thesis(
            id="th2",
            entity_id="BETA",
            horizon="3M",
            statement="BETA lags the sector.",
            as_of=T0,
            created_at=T0,
        )
    )
    store.insert_prediction(
        Prediction(
            id="pr2",
            thesis_id="th2",
            target="direction",
            horizon="3M",
            probability=0.3,
            model_version="baseline-0.1",
            features_hash="fh-2",
            as_of=T0,
            created_at=T0,
        )
    )
    store.close()


def _json_keys(name: str) -> list[str]:
    return json.loads((GOLDEN / name).read_text(encoding="utf-8"))["keys"]


@pytest.mark.parametrize("command", SIX_COMMANDS)
def test_every_command_has_a_help_page(command: str) -> None:
    result = runner.invoke(app, [command, "--help"])

    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output


@pytest.mark.parametrize(
    ("command", "golden"),
    [
        (["thesis", "list", "--json"], "thesis_list.json"),
        (["forecast", "list", "--json"], "forecast_list.json"),
    ],
)
def test_list_json_matches_the_golden_key_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str], golden: str
) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    _seed_second(path)
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, command)

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    rows = json.loads(result.output)
    assert isinstance(rows, list) and len(rows) == 2
    for row in rows:
        assert sorted(row) == _json_keys(golden)


@pytest.mark.parametrize(
    "command", [["thesis", "list", "--json"], ["forecast", "list", "--json"]]
)
def test_list_json_is_byte_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    _seed_second(path)
    monkeypatch.setenv("JANUS_DB", str(path))

    first = runner.invoke(app, command)
    second = runner.invoke(app, command)

    assert first.exit_code == 0 and second.exit_code == 0
    assert first.output == second.output


def test_features_on_an_empty_store_is_an_empty_json_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANUS_DB", str(tmp_path / "janus.db"))

    result = runner.invoke(app, ["features", "--json"])

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    payload = json.loads(result.output)
    assert payload["features"] == []
    assert payload["as_of"].endswith("+00:00")


def test_features_takes_an_as_of_and_echoes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JANUS_DB", str(tmp_path / "janus.db"))

    result = runner.invoke(app, ["features", "--json", "--as-of", "2026-01-15T00:00:00+00:00"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["as_of"] == "2026-01-15T00:00:00+00:00"


def test_the_cli_does_not_import_dsh(tmp_path: Path) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("DSH_")
    }
    env["JANUS_DB"] = str(tmp_path / "janus.db")
    groups = ", ".join(repr(name) for name in SIX_COMMANDS)
    script = (
        "import sys\n"
        "from typer.testing import CliRunner\n"
        "from janus.cli import app\n"
        f"groups = ({groups},)\n"
        "runner = CliRunner()\n"
        "for name in groups:\n"
        "    result = runner.invoke(app, [name, '--help'])\n"
        "    assert result.exit_code == 0, (name, result.output)\n"
        "result = runner.invoke(app, ['features', '--json'])\n"
        "assert result.exit_code == 0, result.output\n"
        "assert 'dsh' not in sys.modules, sorted(\n"
        "    name for name in sys.modules if name.startswith('dsh')\n"
        ")\n"
        "print('ok')\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "ok"


CUT = datetime(2026, 1, 20, tzinfo=timezone.utc)
CLOSED = datetime(2026, 2, 1, tzinfo=timezone.utc)


def _close_after_the_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Close ``th1`` at ``CLOSED`` through the CLI's own lifecycle root."""

    store = JanusStore(path)
    store.insert_observation(
        Observation(
            id="ob1",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=T0,
            observed_at=T0,
            value={"title": "target reached"},
            raw_hash="hash-ob1",
        )
    )
    store.close()
    monkeypatch.setenv("JANUS_HOME", str(tmp_path / "home"))
    result = runner.invoke(
        app,
        ["thesis", "transition", "th1", "--status", "closed", "--reason", "target reached",
         "--evidence", "ob1", "--as-of", CLOSED.isoformat()],
    )
    assert result.exit_code == 0, result.output


def test_the_list_answers_with_the_status_visible_at_the_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transition after the cut must not leak into `thesis list --as-of`."""

    path = tmp_path / "janus.db"
    _seed(path)
    monkeypatch.setenv("JANUS_DB", str(path))
    _close_after_the_cut(tmp_path, monkeypatch, path)

    listed = runner.invoke(app, ["thesis", "list", "--json", "--as-of", CUT.isoformat()])
    assert listed.exit_code == 0, listed.output
    assert [row["status"] for row in json.loads(listed.output)] == ["active"]

    filtered = runner.invoke(
        app,
        ["thesis", "list", "--json", "--status", "active", "--as-of", CUT.isoformat()],
    )
    assert filtered.exit_code == 0, filtered.output
    assert [row["id"] for row in json.loads(filtered.output)] == ["th1"]

    status = runner.invoke(
        app, ["thesis", "status", "th1", "--json", "--as-of", CUT.isoformat()]
    )
    assert status.exit_code == 0, status.output
    assert json.loads(status.output)["status"] == "active"

    later = runner.invoke(app, ["thesis", "list", "--json", "--as-of", CLOSED.isoformat()])
    assert [row["status"] for row in json.loads(later.output)] == ["closed"]
    now = runner.invoke(app, ["thesis", "list", "--json"])
    assert [row["status"] for row in json.loads(now.output)] == ["closed"]


def test_mcp_audit_filter_and_as_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#424: `janus mcp audit --decision` filters presentation, and `--as-of` is stable.

    The card names ``tests/test_cli.py``; this repo keeps its CLI suite here, so
    the test lives with the other CLI entry points.
    """

    from datetime import timedelta

    from janus.mcp.auth import AuditLedger

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    ledger = AuditLedger(store)
    ledger.append(
        recorded_at=T0,
        caller_id="reader",
        tool="janus_version",
        decision="allowed",
    )
    ledger.append(
        recorded_at=T0 + timedelta(minutes=5),
        caller_id="reader",
        tool="janus_thesis_create",
        decision="denied",
        code="scope_denied",
    )
    ledger.append(
        recorded_at=T0 + timedelta(minutes=6),
        caller_id="reader",
        tool="janus_theses",
        decision="allowed",
    )
    store.close()

    monkeypatch.setenv("JANUS_DB", str(path))
    command = [
        "mcp",
        "audit",
        "--decision",
        "allowed",
        "--as-of",
        (T0 + timedelta(minutes=10)).isoformat(),
        "--json",
    ]
    first = runner.invoke(app, command)
    assert first.exit_code == 0, first.output
    allowed = json.loads(first.output)
    assert [row["tool"] for row in allowed] == ["janus_version", "janus_theses"]
    assert {row["decision"] for row in allowed} == {"allowed"}
    assert [row["seq"] for row in allowed] == sorted(row["seq"] for row in allowed)

    second = runner.invoke(app, command)
    assert second.output == first.output  # deterministic across runs

    denied = runner.invoke(
        app, ["mcp", "audit", "--decision", "denied", "--json"]
    )
    assert denied.exit_code == 0, denied.output
    assert [row["tool"] for row in json.loads(denied.output)] == ["janus_thesis_create"]

    everything = runner.invoke(app, ["mcp", "audit", "--json"])
    assert everything.exit_code == 0, everything.output
    assert [row["tool"] for row in json.loads(everything.output)] == [
        "janus_version",
        "janus_thesis_create",
        "janus_theses",
    ]


def test_the_mcp_audit_trail_and_the_chain_are_separate_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#496: the MCP trail keeps its own Typer; `janus audit` is still the chain.

    Both names used to be bound to one module-level ``audit_app`` object, so the
    second assignment won: ``mcp audit`` mounted the chain app, and bare
    ``janus audit --db …`` ran the MCP listing on a store it was not supposed to
    read. Pins both help surfaces and the bare-verb behaviour.
    """

    from janus.mcp.auth import AuditLedger

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    AuditLedger(store).append(
        recorded_at=T0, caller_id="reader", tool="janus_version", decision="allowed"
    )
    store.close()
    monkeypatch.setenv("JANUS_DB", str(path))

    trail = runner.invoke(app, ["mcp", "audit", "--help"])
    assert trail.exit_code == 0, trail.output

    chain = runner.invoke(app, ["audit", "--help"])
    assert chain.exit_code == 0, chain.output

    # Ask the commands what they expose instead of reading the rendered help.
    # Rich colours an option name as several spans on GitHub Actions
    # (``-\x1b[0m-decision``), so a substring test on the help text asserts the
    # renderer's styling and fails only on CI. Both help pages still have to
    # render (the exit codes above), and the names below are the product facts.
    group = get_command(app)
    trail_command = group.commands["mcp"].commands["audit"]
    assert trail_command.help is not None
    assert trail_command.help.startswith("Show the append-only MCP audit trail")
    assert "stats" in trail_command.commands
    assert "--decision" in {
        option for param in trail_command.params for option in param.opts
    }

    chain_command = group.commands["audit"]
    assert chain_command.help is not None
    assert chain_command.help.startswith("Verify the tamper-evident audit chain")
    for command in ("verify", "citations", "backfill", "export"):
        assert command in chain_command.commands
    assert "--decision" not in {
        option for param in chain_command.params for option in param.opts
    }

    # No callback on the chain group: the old name asks for a subcommand
    # instead of silently listing MCP rows from the environment's store.
    bare = runner.invoke(app, ["audit"])
    assert bare.exit_code == 2, bare.output
    assert "Missing command" in bare.output
    assert "janus_version" not in bare.output
    assert "rows=" not in bare.output

    stats = runner.invoke(app, ["mcp", "audit", "stats", "--db", str(path)])
    assert stats.exit_code == 0, stats.output
    assert "rows=1" in stats.output
