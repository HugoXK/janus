"""Offline `janus sentiment import` and store-backed `sentiment features` contract."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import open_store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "sentiment" / "items.json"
AS_OF = "2026-02-24T00:00:00+00:00"
runner = CliRunner()


def _rows(tmp_path, rows, name="rows.json"):
    path = tmp_path / name
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def _run(*args):
    return runner.invoke(app, list(args))


def _features(db, *extra):
    return _run("sentiment", "features", "--entity", "ACME", "--as-of", AS_OF,
                "--db", str(db), "--json", *extra)


def _import(path, db, *extra):
    return _run("sentiment", "import", "--entity", "ACME", "--input", str(path),
                "--db", str(db), "--json", *extra)


def _count(db):
    with closing(open_store(str(db))) as store:
        return store.connection.execute("SELECT COUNT(*) FROM observation").fetchone()[0]


def test_fixture_import_provenance_reimport_and_store_parity(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    result = _import(FIXTURE, db, "--source", "operator")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert (payload["status"], payload["imported"], payload["unchanged"],
            payload["source"]) == ("imported", 3, 0, "operator")
    assert payload["ids"] == sorted(payload["ids"])
    with closing(open_store(str(db))) as store:
        observed = {i: store.get_observation(i).observed_at for i in payload["ids"]}
        for row in json.loads(FIXTURE.read_text(encoding="utf-8")):
            canonical = json.dumps(
                row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            obs = store.get_observation(f"sentiment:ACME:{digest}")
            assert obs is not None and (obs.kind, obs.source, obs.value, obs.raw_hash) == (
                ObservationKind.sentiment, "operator", row, f"sha256:{digest}")
            assert obs.published_at == datetime.fromisoformat(row["published_at"])
            assert obs.observed_at.tzinfo is not None
    assert _count(db) == 3
    second = _import(FIXTURE, db)
    assert second.exit_code == 0, second.output
    second_payload = json.loads(second.stdout)
    assert (second_payload["status"], second_payload["imported"],
            second_payload["unchanged"]) == ("unchanged", 0, 3)
    with closing(open_store(str(db))) as store:
        assert all(store.get_observation(i).observed_at == s for i, s in observed.items())
    extra = {"source": "wire-primary", "published_at": "2026-02-23T23:00:00+00:00",
             "score": 0.1, "credibility": "primary"}
    third = _import(_rows(tmp_path, [extra], "extra.json"), db)
    assert third.exit_code == 0, third.output
    third_payload = json.loads(third.stdout)
    assert third_payload["imported"] == 1 and third_payload["ids"][0] not in payload["ids"]
    assert len(set(payload["ids"]) | set(third_payload["ids"])) == 4 and _count(db) == 4
    baseline = json.loads(_features(db).stdout)
    future = {"source": "wire-primary", "published_at": "2026-02-25T00:00:00+00:00",
              "score": -1.0, "credibility": "primary"}
    assert _import(_rows(tmp_path, [future], "future.json"), db).exit_code == 0
    after = json.loads(_features(db).stdout)
    assert after["coverage"]["items_dropped_future"] == (
        baseline["coverage"]["items_dropped_future"] + 1)
    assert (after["sentiment_score"], after["coverage"]["items_used"]) == (
        baseline["sentiment_score"], baseline["coverage"]["items_used"])
    rows = json.loads(FIXTURE.read_text(encoding="utf-8")) + [extra, future]
    direct = _run("sentiment", "features", "--as-of", AS_OF, "--input",
                  str(_rows(tmp_path, rows, "all.json")), "--json")
    assert direct.exit_code == 0 and direct.stdout == _features(db).stdout


@pytest.mark.parametrize(("field", "change"), [
    ("published_at", "2026-02-22T18:00:00"), ("score", 1.5), ("score", 10**400),
    ("credibility", "rumor"), ("source", None),
])
def test_invalid_row_exits_2_names_row_and_field_writes_nothing(tmp_path, field, change):
    db = tmp_path / "janus.db"
    assert _import(FIXTURE, db).exit_code == 0
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if change is None:
        rows[2].pop(field)
    else:
        rows[2][field] = change
    result = _import(_rows(tmp_path, rows), db, "--source", "operator")
    assert result.exit_code == 2, result.output
    assert "error [sentiment-import]" in result.output and "row 2" in result.output
    assert field in result.output and _count(db) == 3


@pytest.mark.parametrize("payload", ['{"source": "wire"}', "[bad json"])
def test_non_list_or_unparseable_file_exits_2_writes_nothing(tmp_path, payload):
    db, path = tmp_path / "janus.db", tmp_path / "broken.json"
    path.write_text(payload, encoding="utf-8")
    result = _import(path, db)
    assert result.exit_code == 2, result.output
    assert "error [sentiment-import]" in result.output and _count(db) == 0


def test_malformed_stored_value_exits_2_naming_observation(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    with closing(open_store(str(db))) as store:
        store.insert_observation(Observation(
            id="sentiment:ACME:broken", entity_id="ACME", kind=ObservationKind.sentiment,
            source="import", published_at=datetime(2026, 2, 23, 23, tzinfo=timezone.utc),
            observed_at=datetime(2026, 2, 24, tzinfo=timezone.utc),
            value={"source": "wire", "published_at": AS_OF, "credibility": "primary"},
            raw_hash="sha256:" + "0" * 64))
    result = _features(db)
    assert result.exit_code == 2, result.output
    assert "sentiment:ACME:broken" in result.output and "score" in result.output


def test_store_read_is_order_and_hashseed_stable(tmp_path: Path) -> None:
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    dbs = (tmp_path / "one.db", tmp_path / "two.db")
    assert _import(FIXTURE, dbs[0]).exit_code == 0
    assert _import(_rows(tmp_path, [rows[2], rows[0], rows[1]]), dbs[1]).exit_code == 0
    for extra in ((), ("--half-life-hours", "12")):
        one, two = (_features(db, *extra) for db in dbs)
        assert one.exit_code == 0 and one.stdout == two.stdout
    cmd = [sys.executable, "-c", "from janus.cli import app; app()",
           "sentiment", "features", "--entity", "ACME", "--as-of", AS_OF,
           "--db", str(dbs[0]), "--half-life-hours", "12", "--json"]
    env_base = {**os.environ,
                "PYTHONPATH": str(ROOT / "core") + os.pathsep + os.environ.get("PYTHONPATH", "")}
    outs = [subprocess.run(cmd, capture_output=True, text=True,
                           env={**env_base, "PYTHONHASHSEED": seed}) for seed in ("0", "12345")]
    assert all(done.returncode == 0 for done in outs), [done.stderr for done in outs]
    assert outs[0].stdout == outs[1].stdout


def test_features_store_mode_usage_errors_exit_2(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    for extra in (["--db", str(db)], ["--entity", "ACME"], [],
                  ["--input", str(FIXTURE), "--db", str(db)],
                  ["--input", str(FIXTURE), "--entity", "ACME"]):
        result = _run("sentiment", "features", "--as-of", AS_OF, "--json", *extra)
        assert result.exit_code == 2, (extra, result.output)
        assert "Traceback" not in result.output


def test_features_store_mode_refuses_missing_store_without_creating_it(tmp_path: Path) -> None:
    db = tmp_path / "missing.db"
    result = _features(db)
    assert result.exit_code == 1, result.output
    assert "store_unavailable" in result.output and "no store at" in result.output
    assert not db.exists()


def test_features_store_mode_is_read_only_over_existing_store(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _import(FIXTURE, db).exit_code == 0
    before = db.read_bytes()
    result = _features(db)
    assert result.exit_code == 0, result.output
    assert db.read_bytes() == before and _count(db) == 3


def _huge_int_fixture(tmp_path: Path, field: str) -> Path:
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rows[0][field] = "__HUGE__"
    text = json.dumps(rows).replace('"__HUGE__"', "1" + "0" * 4300)
    path = tmp_path / f"huge-int-{field}.json"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("field", ["score", "extra"])
def test_unparseable_huge_integer_literal_exits_2_import_and_features(
    tmp_path: Path, field: str
) -> None:
    path = _huge_int_fixture(tmp_path, field)
    with pytest.raises(ValueError):
        json.loads(path.read_text(encoding="utf-8"))
    db = tmp_path / "janus.db"
    imported = _import(path, db)
    assert imported.exit_code == 2, imported.output
    assert "error [sentiment-import]" in imported.output
    assert "Traceback" not in imported.output and not db.exists()
    result = _run("sentiment", "features", "--as-of", AS_OF, "--input", str(path), "--json")
    assert result.exit_code == 2, result.output
    assert "invalid sentiment input" in result.output and "Traceback" not in result.output
