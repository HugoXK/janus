"""``janus asof --json``: the point-in-time read as a document (#692).

The text path is the product's oldest output and stays byte-identical. These
tests pin the JSON shape, the shared query, the empty result and the error path
that must not print a partial document.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore

runner = CliRunner()
AS_OF = datetime(2026, 1, 15, tzinfo=timezone.utc)
ROW_KEYS = {"id", "entity_id", "kind", "source", "published_at", "observed_at", "value"}


def _observation(obs_id: str, published_at: datetime, close: float) -> Observation:
    return Observation(
        id=obs_id,
        entity_id="ACME",
        kind=ObservationKind.price,
        source="fixture",
        published_at=published_at,
        observed_at=published_at,
        value={"close": close},
        raw_hash=obs_id,
        snapshot_id="s1",
    )


def _store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("JANUS_HOME", str(tmp_path))
    db = tmp_path / "janus.db"
    store = JanusStore(db)
    store.insert_observation(_observation("older", AS_OF - timedelta(days=2), 99.0))
    store.insert_observation(_observation("newer", AS_OF - timedelta(days=1), 100.0))
    store.close()
    return db


def _invoke(db: Path, *extra: str):
    return runner.invoke(app, ["asof", "ACME", AS_OF.isoformat(), "--db", str(db), *extra])


def test_json_shape_and_row_order_match_the_text_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _store(tmp_path, monkeypatch)
    result = _invoke(db, "--json")
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert set(document) == {"as_of", "mode", "snapshot", "limit", "offset", "rows"}
    assert document["as_of"] == AS_OF.isoformat()
    assert document["mode"] == "published"
    assert document["snapshot"] is None
    assert document["limit"] is None
    assert document["offset"] == 0
    assert [row["id"] for row in document["rows"]] == ["older", "newer"]
    assert all(set(row) == ROW_KEYS for row in document["rows"])
    assert document["rows"][-1]["kind"] == "price"
    assert document["rows"][-1]["value"] == {"close": 100.0}
    assert document["rows"][-1]["published_at"] == "2026-01-14T00:00:00Z"


def test_filters_are_echoed_and_limit_is_effective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _store(tmp_path, monkeypatch)
    result = _invoke(db, "--json", "--limit", "1", "--offset", "1", "--snapshot", "s1")
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["limit"] == 1
    assert document["offset"] == 1
    assert document["snapshot"] == "s1"
    assert [row["id"] for row in document["rows"]] == ["newer"]


def test_empty_result_is_an_empty_rows_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _store(tmp_path, monkeypatch)
    result = _invoke(db, "--json", "--snapshot", "absent")
    assert result.exit_code == 0
    document = json.loads(result.stdout)
    assert document["rows"] == []
    assert "no observations" not in result.stdout


def test_an_invalid_kind_still_exits_2_and_prints_no_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _store(tmp_path, monkeypatch)
    result = _invoke(db, "--json", "--kind", "not-a-kind")
    assert result.exit_code == 2
    assert result.stdout.strip() == ""
    assert "kind must be one of" in result.output


def test_the_text_path_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _store(tmp_path, monkeypatch)
    result = _invoke(db)
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0] == (
        f"2 observation(s) for ACME as of {AS_OF.isoformat()} (mode=published, snapshot=-)"
    )
    assert lines[1].startswith("- ") and lines[1].endswith("price fixture {'close': 99.0}")
    assert lines[2].startswith("- ") and lines[2].endswith("price fixture {'close': 100.0}")
