from __future__ import annotations

from datetime import datetime, timezone

from typer.testing import CliRunner

from janus import __version__
from janus.cli import app
from janus.contracts import SCHEMA_VERSION
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()


def test_quickstart_initialises_a_fresh_store(tmp_path) -> None:
    path = tmp_path / "janus.db"

    result = runner.invoke(app, ["quickstart", "--db", str(path)])

    assert result.exit_code == 0, result.output
    assert "Janus quickstart" in result.output
    assert f"version:      {__version__} (schema {SCHEMA_VERSION})" in result.output
    assert f"database:     {path}" in result.output
    assert "observations: 0" in result.output
    assert "janus serve --db" in result.output
    assert path.exists()


def test_quickstart_serve_continues_into_the_local_api(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    calls: dict[str, object] = {}

    def fake_serve(**kwargs: object) -> None:
        calls.update(kwargs)

    monkeypatch.setattr("janus.cli.serve", fake_serve)

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--db",
            str(path),
            "--serve",
            "--host",
            "127.0.0.1",
            "--port",
            "8899",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == {
        "host": "127.0.0.1",
        "port": 8899,
        "db": str(path),
        "team_tokens": None,
        "audit_log": None,
    }


def test_quickstart_is_idempotent_and_reports_existing_rows(tmp_path) -> None:
    path = tmp_path / "janus.db"
    store = JanusStore(path)
    store.insert_observation(
        Observation(
            id="price-1",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            value={"close": 10.0},
            raw_hash="0" * 64,
        )
    )
    store.close()

    first = runner.invoke(app, ["quickstart", "--db", str(path)])
    second = runner.invoke(app, ["quickstart", "--db", str(path)])

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert "observations: 1" in first.output
    assert "observations: 1" in second.output
    assert "The store is empty" not in first.output
