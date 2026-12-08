from __future__ import annotations

import json

from typer.testing import CliRunner

from janus import __version__
from janus.cli import app
from janus.contracts import SCHEMA_VERSION


def test_version_text_contract_is_unchanged() -> None:
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == f"janus {__version__} (schema {SCHEMA_VERSION})"


def test_version_json_is_machine_readable() -> None:
    result = CliRunner().invoke(app, ["version", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "version": __version__,
        "schema_version": SCHEMA_VERSION,
    }
