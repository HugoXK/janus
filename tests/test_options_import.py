"""Offline `janus options import` contract for fixture-shaped chain snapshots."""

from __future__ import annotations

from contextlib import closing

import copy
import json
from pathlib import Path

from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import Observation
from janus.memory.store import open_store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "options" / "ACME" / "complete.json"
PACK = "2026-02-15T00:00:00+00:00"
runner = CliRunner()


def _implied(db: Path) -> str:
    result = runner.invoke(
        app,
        ["options", "implied", "--entity", "ACME", "--as-of", PACK, "--db", str(db), "--json"],
    )
    assert result.exit_code == 0, result.output
    return result.stdout


def _seed(path: Path) -> None:
    with closing(open_store(str(path))) as store:
        store.insert_observation(Observation(**json.loads(FIXTURE.read_text(encoding="utf-8"))))


def _invoke(input_path: Path, db: Path, *extra: str):
    return runner.invoke(
        app,
        ["options", "import", "--input", str(input_path), "--db", str(db), *extra],
    )


def _write(tmp_path: Path, document: dict) -> Path:
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _count(db: Path) -> int:
    with closing(open_store(str(db))) as store:
        return store.connection.execute("SELECT COUNT(*) FROM observation").fetchone()[0]


def test_import_stores_one_snapshot_and_matches_fixture_read_path(tmp_path: Path) -> None:
    imported = tmp_path / "imported.db"
    result = _invoke(FIXTURE, imported, "--json")
    assert result.exit_code == 0, result.output
    assert _count(imported) == 1
    seeded = tmp_path / "seeded.db"
    _seed(seeded)
    assert json.loads(_implied(imported)) == json.loads(_implied(seeded))
    assert _implied(imported) == _implied(seeded)


def test_source_override_and_idempotent_reimport(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    first = _invoke(FIXTURE, db, "--source", "operator", "--json")
    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["source"] == "operator"
    second = _invoke(FIXTURE, db, "--source", "operator", "--json")
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["status"] == "unchanged"
    assert _count(db) == 1


def test_same_id_different_content_is_refused_without_overwrite(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _invoke(FIXTURE, db).exit_code == 0
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    document["source"] = "other"
    result = _invoke(_write(tmp_path, document), db)
    assert result.exit_code == 2, result.output
    assert "already exists with different content" in result.output
    assert _count(db) == 1
    with closing(open_store(str(db))) as store:
        assert store.get_observation(document["id"]).source == "fixture"


def test_invalid_documents_exit_two_name_the_field_and_write_nothing(tmp_path: Path) -> None:
    def contract(document: dict) -> dict:
        return document["value"]["expiries"][0]["contracts"][0]

    base = json.loads(FIXTURE.read_text(encoding="utf-8"))
    db = tmp_path / "janus.db"
    assert _invoke(FIXTURE, db).exit_code == 0
    mutations = [
        ("kind", lambda d: d.update(kind="price")),
        ("published_at", lambda d: d.update(published_at="2026-02-13T21:00:00")),
        ("observed_at", lambda d: d.update(observed_at="2026-02-13T21:00:00")),
        ("id", lambda d: d.update(id="options:ACME:nope")),
        ("raw_hash", lambda d: d.update(raw_hash="sha256:" + "0" * 64)),
        ("value.expiries", lambda d: d["value"].update(expiries=[])),
        ("right", lambda d: contract(d).update(right="straddle")),
        ("strike", lambda d: contract(d).update(strike=0)),
        ("open_interest", lambda d: contract(d).pop("open_interest")),
        ("implied_vol", lambda d: contract(d).update(implied_vol=4.0)),
    ]
    for field, mutate in mutations:
        document = copy.deepcopy(base)
        mutate(document)
        result = _invoke(_write(tmp_path, document), db)
        assert result.exit_code == 2, (field, result.output)
        assert field in result.output, (field, result.output)
        assert _count(db) == 1, field


def test_non_utf8_input_exits_two_and_writes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _invoke(FIXTURE, db).exit_code == 0
    bad = tmp_path / "non-utf8.json"
    bad.write_bytes(b"\xff\xfe{}")
    result = _invoke(bad, db)
    assert result.exit_code == 2, result.output
    assert "error [option-import]: input is not valid UTF-8" in result.output
    assert _count(db) == 1


def test_overflowing_integer_exits_two_names_field_and_writes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _invoke(FIXTURE, db).exit_code == 0
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    document["value"]["expiries"][0]["contracts"][0]["strike"] = 10**400
    result = _invoke(_write(tmp_path, document), db)
    assert result.exit_code == 2, result.output
    assert (
        "error [option-import]: value.expiries[0].contracts[0].strike must be a finite number"
        in result.output
    )
    assert _count(db) == 1


def test_future_snapshot_is_not_selected_as_of(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    next_day = ROOT / "tests" / "fixtures" / "options" / "ACME" / "next_day.json"
    assert _invoke(FIXTURE, db).exit_code == 0
    assert _invoke(next_day, db).exit_code == 0
    result = runner.invoke(
        app,
        [
            "options", "implied", "--entity", "ACME", "--as-of",
            "2026-02-14T00:00:00+00:00", "--db", str(db), "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["observation_id"] == "options:ACME:2026-02-13T21:00:00+00:00"
