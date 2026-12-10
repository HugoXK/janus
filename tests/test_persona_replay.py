"""`janus persona replay` prints one deterministic held-out fidelity row (#771)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.store import JanusStore
from janus.persona.profile import DIMENSIONS
from janus.persona.weighting import build_persona

AS_OF = datetime(2026, 1, 15, tzinfo=timezone.utc)
CREATED = datetime(2026, 1, 1, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "persona" / "evolution.json"
DIGEST = "1a5049191bb542b1ba92dd40bc78e846c590b6267d04e69414eeffa532b67edf"

runner = CliRunner()


def _seed(tmp_path: Path) -> Path:
    """Insert one fixed persona and return the store path."""

    path = tmp_path / "janus.db"
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile["rsi_14"] = 1.0
    persona = build_persona(profile=profile, name="Fixture", persona_id="p1")
    store = JanusStore(str(path))
    try:
        store.insert_persona(persona.model_copy(update={"created_at": CREATED}))
    finally:
        store.close()
    return path


def _invoke(path: Path, *extra: str, as_of: str = AS_OF.isoformat(), persona: str = "p1"):
    return runner.invoke(
        app,
        [
            "persona",
            "replay",
            "--scenarios",
            str(FIXTURE),
            "--persona",
            persona,
            "--as-of",
            as_of,
            "--db",
            str(path),
            *extra,
        ],
    )


def _stderr(result) -> str:
    try:
        return result.stderr
    except (ValueError, AttributeError):  # pragma: no cover - very old Click
        return ""


def test_json_and_text_print_the_same_nine_fields(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    payload = _invoke(path, "--json")
    assert payload.exit_code == 0, payload.output
    row = json.loads(payload.output)
    assert set(row) == {
        "persona_id",
        "as_of",
        "n",
        "brier",
        "log_loss",
        "score",
        "holdout_n",
        "train_n",
        "digest",
    }

    text = _invoke(path)
    assert text.exit_code == 0, text.output
    line = text.output.strip()
    assert "\n" not in line
    assert line.startswith("persona_id=p1 ")
    for name in ("as_of", "n", "brier", "log_loss", "score", "holdout_n", "train_n", "digest"):
        assert f"{name}=" in line


def test_digest_is_pinned_and_stable_across_two_runs(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    first = json.loads(_invoke(path, "--json").output)
    second = json.loads(_invoke(path, "--json").output)

    assert first["digest"] == DIGEST
    assert first == second
    assert first["n"] == 4
    assert first["train_n"] == 4
    assert first["holdout_n"] == 2
    assert first["brier"] == pytest.approx(0.21028662713731155)
    assert first["score"] == pytest.approx(0.7897133728626884)


def test_a_scenario_resolved_after_as_of_does_not_move_the_row(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    before = json.loads(_invoke(path, "--json").output)

    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload["scenarios"].append(
        {
            "id": "ev-2026-02-19",
            "entity_id": "ACME",
            "as_of": "2025-11-25T00:00:00+00:00",
            "resolved_at": "2026-02-19T00:00:00+00:00",
            "outcome": 0.0,
            "features": {"rsi_14": 20.0, "return_21d": -0.08, "breadth": 0.1},
            "realized_return": -0.07,
            "horizon": "1M",
        }
    )
    extended = tmp_path / "extended.json"
    extended.write_text(json.dumps(payload), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "persona",
            "replay",
            "--scenarios",
            str(extended),
            "--persona",
            "p1",
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(path),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    after = json.loads(result.output)
    assert after["n"] == before["n"]
    assert after["brier"] == before["brier"]
    assert after["score"] == before["score"]
    assert after["digest"] == before["digest"]


def test_a_scenario_resolved_exactly_at_as_of_is_train(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    scenarios = [
        {
            "id": "before",
            "entity_id": "ACME",
            "as_of": "2025-11-25T00:00:00+00:00",
            "resolved_at": (AS_OF - timedelta(days=1)).isoformat(),
            "outcome": 1.0,
            "features": {"rsi_14": 65.0, "return_21d": 0.05, "breadth": 0.7},
        },
        {
            "id": "at-cut",
            "entity_id": "ACME",
            "as_of": "2025-11-25T00:00:00+00:00",
            "resolved_at": AS_OF.isoformat(),
            "outcome": 0.0,
            "features": {"rsi_14": 35.0, "return_21d": -0.04, "breadth": 0.3},
        },
        {
            "id": "after-1",
            "entity_id": "ACME",
            "as_of": "2025-11-25T00:00:00+00:00",
            "resolved_at": (AS_OF + timedelta(days=1)).isoformat(),
            "outcome": 1.0,
            "features": {"rsi_14": 60.0, "return_21d": 0.03, "breadth": 0.62},
        },
        {
            "id": "after-2",
            "entity_id": "ACME",
            "as_of": "2025-11-25T00:00:00+00:00",
            "resolved_at": (AS_OF + timedelta(days=2)).isoformat(),
            "outcome": 0.0,
            "features": {"rsi_14": 42.0, "return_21d": -0.02, "breadth": 0.45},
        },
    ]
    cut_file = tmp_path / "cut.json"
    cut_file.write_text(json.dumps({"scenarios": scenarios}), encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "persona",
            "replay",
            "--scenarios",
            str(cut_file),
            "--persona",
            "p1",
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(path),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    row = json.loads(result.output)
    assert row["train_n"] == 2
    assert row["holdout_n"] == 2
    assert row["n"] == 2


def test_an_unknown_persona_is_a_named_window_error(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    result = _invoke(path, persona="missing")
    assert result.exit_code == 2
    text = result.output + _stderr(result)
    assert "error: window_invalid:" in text
    assert "unknown persona 'missing'" in text
    assert "Traceback" not in text


def test_a_naive_as_of_is_a_named_window_error(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    result = _invoke(path, as_of="2026-01-15")
    assert result.exit_code == 2
    text = result.output + _stderr(result)
    assert "error: window_invalid:" in text
    assert "--as-of" in text
    assert "Traceback" not in text


def test_an_empty_holdout_is_a_named_holdout_error(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    result = _invoke(path, as_of="2026-03-01T00:00:00+00:00")
    assert result.exit_code == 2
    text = result.output + _stderr(result)
    assert "error: holdout_empty:" in text
    assert "Traceback" not in text


def test_a_missing_db_path_is_refused_and_creates_nothing(tmp_path: Path) -> None:
    """The read must not create a store: a missing --db path is a named error."""

    missing = tmp_path / "absent.db"
    result = _invoke(missing)
    assert result.exit_code == 1
    text = result.output + _stderr(result)
    assert "error [store_unavailable]:" in text
    assert "Traceback" not in text
    assert not missing.exists()
    assert not (tmp_path / "absent.db-wal").exists()


def test_a_zero_byte_db_path_is_refused_and_stays_empty(tmp_path: Path) -> None:
    """An empty file is not a store: it must not be migrated into one."""

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    result = _invoke(empty)
    assert result.exit_code == 1
    text = result.output + _stderr(result)
    assert "error [store_unavailable]:" in text
    assert "Traceback" not in text
    assert empty.read_bytes() == b""
    assert not (tmp_path / "empty.db-wal").exists()


def test_a_foreign_sqlite_database_is_refused_and_untouched(tmp_path: Path) -> None:
    """A SQLite file without the Janus schema must not gain forty Janus tables."""

    import sqlite3

    foreign = tmp_path / "notes.db"
    connection = sqlite3.connect(str(foreign))
    try:
        connection.execute("CREATE TABLE notes (body TEXT NOT NULL)")
        connection.execute("INSERT INTO notes (body) VALUES ('keep me')")
        connection.commit()
    finally:
        connection.close()
    before = foreign.read_bytes()
    result = _invoke(foreign)
    assert result.exit_code == 1
    text = result.output + _stderr(result)
    assert "error [store_unavailable]:" in text
    assert "not a Janus store" in text
    assert "Traceback" not in text
    assert foreign.read_bytes() == before
    assert foreign.stat().st_size == len(before)
    assert not (tmp_path / "notes.db-wal").exists()
    connection = sqlite3.connect(str(foreign))
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert connection.execute("SELECT body FROM notes").fetchone() == ("keep me",)
    finally:
        connection.close()
    assert tables == {"notes"}


def test_a_run_leaves_an_existing_store_byte_identical(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    before = path.read_bytes()
    payload = _invoke(path, "--json")
    assert payload.exit_code == 0, payload.output
    assert path.read_bytes() == before


def test_a_store_a_writer_still_holds_open_is_replayed(tmp_path: Path) -> None:
    """F1 (#798): the schema can still live in the WAL when replay reads it."""

    path = tmp_path / "live.db"
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile["rsi_14"] = 1.0
    persona = build_persona(profile=profile, name="Fixture", persona_id="p1")
    store = JanusStore(str(path))
    try:
        store.insert_persona(persona.model_copy(update={"created_at": CREATED}))
        before = path.read_bytes()
        payload = _invoke(path, "--json")
        assert payload.exit_code == 0, payload.output + _stderr(payload)
        assert json.loads(payload.output)["digest"] == DIGEST
        # The writer is still open: replay read the un-checkpointed rows and did
        # not touch the store file.
        assert path.read_bytes() == before
        assert store.get_persona("p1") is not None
    finally:
        store.close()


def test_a_store_behind_the_running_schema_is_refused_not_migrated(
    tmp_path: Path,
) -> None:
    """F2 (#798): the read path must not migrate a store the write path owns."""

    path = _seed(tmp_path)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "DELETE FROM schema_migrations "
            "WHERE version = (SELECT MAX(version) FROM schema_migrations)"
        )
        connection.commit()
    finally:
        connection.close()
    before = path.read_bytes()
    payload = _invoke(path, "--json")
    assert payload.exit_code == 1
    text = payload.output + _stderr(payload)
    assert "error [store_unavailable]:" in text
    assert "janus schema migrate" in text
    assert "Traceback" not in text
    assert path.read_bytes() == before
