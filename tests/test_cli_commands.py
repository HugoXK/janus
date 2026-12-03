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
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Prediction, Thesis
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
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, command)

    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    rows = json.loads(result.output)
    assert isinstance(rows, list) and len(rows) == 1
    assert sorted(rows[0]) == _json_keys(golden)


def test_list_json_is_byte_stable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "janus.db"
    _seed(path)
    monkeypatch.setenv("JANUS_DB", str(path))

    first = runner.invoke(app, ["forecast", "list", "--json"])
    second = runner.invoke(app, ["forecast", "list", "--json"])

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
    script = (
        "import sys\n"
        "from typer.testing import CliRunner\n"
        "from janus.cli import app\n"
        "result = CliRunner().invoke(app, ['features', '--json'])\n"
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
