"""Offline short-interest import and as-of read contracts (#1124)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from janus.analysis.short_interest import ShortInterestDataError, short_interest_features
from janus.cli import app
from janus.contracts import SCHEMA_VERSION, check_schema
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import open_store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/short_interest/ACME.json"
AS_OF = "2026-02-15T00:00:00+00:00"
runner = CliRunner()

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI styling: under CI Typer forces colour and splits option names."""

    return _ANSI.sub("", text)


def _doc() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _import(path: Path, db: Path, *extra: str):
    return runner.invoke(
        app, ["short-interest", "import", "--input", str(path), "--db", str(db), *extra]
    )


def _features(db: Path, *extra: str):
    return runner.invoke(
        app, ["short-interest", "features", "--entity", "ACME", "--db", str(db), *extra]
    )


def _json(result) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _count(db: Path) -> int:
    with closing(open_store(str(db))) as store:
        return store.connection.execute("SELECT COUNT(*) FROM observation").fetchone()[0]


def _write(tmp_path: Path, document: Any) -> Path:
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _seed(db: Path, *documents: dict[str, Any]) -> None:
    with closing(open_store(str(db))) as store:
        for document in documents:
            store.insert_observation(Observation(**document))


def _stamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_import_idempotent_preserves_observed_at_and_refuses_conflicts(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    first = _import(FIXTURE, db, "--source", "operator", "--json")
    assert _json(first) == {
        "status": "imported", "id": "short_interest:ACME:2026-02-13",
        "entity_id": "ACME", "source": "operator",
    }
    assert _count(db) == 1
    with closing(open_store(str(db))) as store:
        row = store.get_observation("short_interest:ACME:2026-02-13")
        assert row is not None and row.kind == ObservationKind.short_interest
        assert row.value == _doc()["value"] and row.raw_hash == _doc()["raw_hash"]
        kept = row.observed_at.isoformat()
    later = _doc()
    later["observed_at"] = "2026-02-20T00:00:00+00:00"
    again = _import(_write(tmp_path, later), db, "--source", "operator", "--json")
    assert _json(again)["status"] == "unchanged" and _count(db) == 1
    with closing(open_store(str(db))) as store:
        assert store.get_observation(later["id"]).observed_at.isoformat() == kept

    changed = _doc()
    changed["value"]["short_interest_shares"] = 1250001
    canonical = json.dumps(changed["value"], sort_keys=True, separators=(",", ":"))
    changed["raw_hash"] = "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
    conflict = _import(_write(tmp_path, changed), db)
    assert conflict.exit_code == 2 and "short_interest:ACME:2026-02-13" in conflict.output
    bad_hash = _doc()
    bad_hash["raw_hash"] = "sha256:" + "0" * 64
    refused = _import(_write(tmp_path, bad_hash), db)
    assert refused.exit_code == 2 and "raw_hash" in refused.output
    assert "short_interest:ACME:2026-02-13" in refused.output
    assert _count(db) == 1
    with closing(open_store(str(db))) as store:
        assert store.get_observation(changed["id"]).value["short_interest_shares"] == 1250000

    missing_source = _doc()
    missing_source.pop("source")
    fallback = _import(
        _write(tmp_path, missing_source), tmp_path / "fallback.db", "--source", "wire", "--json"
    )
    assert _json(fallback)["source"] == "wire"


@pytest.mark.parametrize(("field", "mutate"), [
    ("kind", lambda d: d.update(kind="price")),
    ("entity_id", lambda d: d.update(entity_id="bad id!")),
    ("id", lambda d: d.update(id="short_interest:ACME:nope")),
    ("raw_hash", lambda d: d.update(raw_hash="sha256:" + "0" * 64)),
    ("published_at", lambda d: d.update(published_at="2026-02-14T01:00:00")),
    ("observed_at", lambda d: d.update(observed_at="2026-02-14T01:05:00")),
    ("settlement_date", lambda d: d["value"].update(settlement_date="2026-02-15")),
    ("settlement_date", lambda d: d["value"].update(settlement_date="not-a-date")),
    ("short_interest_shares", lambda d: d["value"].update(short_interest_shares=0)),
    ("short_interest_shares", lambda d: d["value"].update(short_interest_shares=-5)),
    ("short_interest_shares", lambda d: d["value"].update(short_interest_shares=True)),
    ("short_interest_shares", lambda d: d["value"].update(short_interest_shares=1.5)),
    ("short_interest_shares", lambda d: d["value"].pop("short_interest_shares")),
    ("float_shares", lambda d: d["value"].update(float_shares=0)),
    ("float_shares", lambda d: d["value"].update(float_shares=True)),
    ("float_shares", lambda d: d["value"].pop("float_shares")),
    ("days_to_cover", lambda d: d["value"].update(days_to_cover=0)),
    ("days_to_cover", lambda d: d["value"].update(days_to_cover=-1)),
    ("days_to_cover", lambda d: d["value"].update(days_to_cover=True)),
    ("days_to_cover", lambda d: d["value"].update(days_to_cover=float("inf"))),
    ("days_to_cover", lambda d: d["value"].update(days_to_cover=float("nan"))),
    ("source", lambda d: d.pop("source")),
    ("value", lambda d: d.pop("value")),
    ("value", lambda d: d.update(value=[])),
])
def test_invalid_documents_exit_two_name_field_and_write_nothing(
    tmp_path: Path, field: str, mutate
) -> None:
    document = copy.deepcopy(_doc())
    mutate(document)
    db = tmp_path / "janus.db"
    result = _import(_write(tmp_path, document), db)
    assert result.exit_code == 2, result.output
    assert field in result.output, (field, result.output)
    assert _count(db) == 0


@pytest.mark.parametrize("text", ["[]", "null", "not json"])
def test_non_object_or_non_json_input_exits_two_and_writes_nothing(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")
    db = tmp_path / "janus.db"
    result = _import(path, db)
    assert result.exit_code == 2, result.output
    assert "input" in result.output and _count(db) == 0


def test_features_payload_is_exact_and_byte_stable(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _import(FIXTURE, db).exit_code == 0
    first = _features(db, "--as-of", AS_OF, "--json")
    second = _features(db, "--as-of", AS_OF, "--json")
    assert first.exit_code == 0 and first.stdout == second.stdout, first.output
    payload = json.loads(first.stdout)
    assert set(payload) == {
        "as_of", "observation_id", "published_at", "settlement_date",
        "short_interest_shares", "float_shares", "short_interest_pct",
        "days_to_cover", "age_days",
    }
    assert payload == {
        "as_of": AS_OF,
        "observation_id": "short_interest:ACME:2026-02-13",
        "published_at": "2026-02-14T01:00:00+00:00",
        "settlement_date": "2026-02-13",
        "short_interest_shares": 1250000,
        "float_shares": 5000000,
        "short_interest_pct": 0.25,
        "days_to_cover": 2.5,
        "age_days": pytest.approx(23 / 24, abs=1e-12),
    }
    command = [
        sys.executable, "-c", "from janus.cli import app; app()", "short-interest",
        "features", "--entity", "ACME", "--as-of", AS_OF, "--db", str(db), "--json",
    ]
    outputs = []
    for seed in ("0", "12345"):
        env = dict(
            os.environ, PYTHONHASHSEED=seed,
            PYTHONPATH=str(ROOT / "core") + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        completed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1] == first.stdout


def test_selection_newest_at_cut_ties_on_id_and_ignores_future_rows(tmp_path: Path) -> None:
    base = _doc()
    tied = copy.deepcopy(base)
    tied.update(id="short_interest:ACME:zz", raw_hash="sha256:" + "b" * 64)
    tied["value"]["short_interest_shares"] = 1750000
    future = copy.deepcopy(base)
    future.update(id="short_interest:ACME:zzz", published_at="2026-02-20T00:00:00+00:00")
    forward, backward = tmp_path / "forward.db", tmp_path / "backward.db"
    _seed(forward, base, tied, future)
    _seed(backward, future, tied, base)
    first = _features(forward, "--as-of", AS_OF, "--json")
    second = _features(backward, "--as-of", AS_OF, "--json")
    assert first.exit_code == 0 and first.stdout == second.stdout, first.output
    payload = json.loads(first.stdout)
    assert payload["observation_id"] == "short_interest:ACME:zz"
    assert payload["short_interest_pct"] == 0.35
    direct = short_interest_features(
        [Observation(**future), Observation(**base), Observation(**tied)],
        entity_id="ACME", as_of=_stamp(AS_OF),
    )
    assert direct == payload


def test_insufficient_and_future_only_rows_exit_three(tmp_path: Path) -> None:
    empty = tmp_path / "empty.db"
    with closing(open_store(str(empty))):
        pass
    result = _features(empty, "--as-of", AS_OF, "--json")
    assert result.exit_code == 3 and result.stdout == ""
    assert "insufficient data" in result.output and "ACME" in result.output
    assert AS_OF in result.output
    future = _doc()
    future["published_at"] = "2026-02-20T00:00:00+00:00"
    db = tmp_path / "future.db"
    _seed(db, future)
    result = _features(db, "--as-of", AS_OF, "--json")
    assert result.exit_code == 3 and "insufficient data" in result.output
    assert "ACME" in result.output and AS_OF in result.output


def test_stale_is_against_as_of_and_boundary_is_not_stale(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _import(FIXTURE, db).exit_code == 0
    stale = _features(db, "--as-of", "2026-03-17T01:00:00+00:00", "--json")
    assert stale.exit_code == 3 and stale.stdout == ""
    assert "short_interest:ACME:2026-02-13" in stale.output
    assert "age 31.00 days" in stale.output and "2026-03-17T01:00:00+00:00" in stale.output
    boundary = _features(db, "--as-of", "2026-03-16T01:00:00+00:00", "--json")
    assert _json(boundary)["age_days"] == pytest.approx(30.0, abs=1e-12)
    for extra in (["--max-age-days", "-1"], ["--max-age-days", "abc"]):
        result = _features(db, "--as-of", AS_OF, *extra)
        assert result.exit_code == 2 and "--max-age-days" in _plain(result.output), result.output
    naive = _features(db, "--as-of", "2026-02-15T00:00:00")
    assert naive.exit_code == 2 and "--as-of" in _plain(naive.output)


def test_huge_max_age_days_is_a_typed_error_not_an_overflow(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _import(FIXTURE, db).exit_code == 0
    result = _features(db, "--as-of", AS_OF, "--max-age-days", str(10**20))
    assert result.exit_code == 2, result.output
    assert "--max-age-days" in _plain(result.output)
    assert "Traceback" not in result.output
    with pytest.raises(ValueError, match="max_age_days"):
        short_interest_features(
            [Observation(**_doc())],
            entity_id="ACME",
            as_of=_stamp(AS_OF),
            max_age_days=10**20,
        )


@pytest.mark.parametrize("value", [
    {"settlement_date": "2026-02-13"},
    {"settlement_date": "2026-02-13", "short_interest_shares": 0,
     "float_shares": 5000000, "days_to_cover": 2.5},
])
def test_undecodable_stored_row_fails_closed_naming_id(tmp_path: Path, value: Any) -> None:
    document = _doc()
    document.update(id="short_interest:ACME:broken", value=value, raw_hash="sha256:" + "c" * 64)
    db = tmp_path / "broken.db"
    _seed(db, document)
    result = _features(db, "--as-of", AS_OF, "--json")
    assert result.exit_code == 3 and result.stdout == ""
    assert "short_interest:ACME:broken" in result.output
    with pytest.raises(ShortInterestDataError, match="short_interest:ACME:broken"):
        short_interest_features(
            [Observation(**document)], entity_id="ACME", as_of=_stamp(AS_OF)
        )


def test_short_interest_is_an_additive_contract_kind() -> None:
    schema = json.loads((ROOT / "schemas/janus.schema.json").read_text(encoding="utf-8"))
    assert schema["schema_version"] == SCHEMA_VERSION
    kinds = schema["$defs"]["Observation"]["$defs"]["ObservationKind"]["enum"]
    assert "short_interest" in kinds
    assert ObservationKind.short_interest.value == "short_interest"
    ok, detail = check_schema(ROOT / "schemas/janus.schema.json")
    assert ok, detail


def _huge_int_document(tmp_path: Path, field: str, digits: int = 4300) -> Path:
    document = copy.deepcopy(_doc())
    document["value"][field] = "__HUGE__"
    text = json.dumps(document).replace('"__HUGE__"', "1" + "0" * digits)
    path = tmp_path / f"huge-int-{field}.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_huge_integer_literal_exits_two_and_writes_nothing(tmp_path: Path) -> None:
    path = _huge_int_document(tmp_path, "short_interest_shares")
    db = tmp_path / "janus.db"
    result = _import(path, db)
    assert result.exit_code == 2, result.output
    assert "input is not valid JSON" in result.output
    assert "Traceback" not in result.output and not db.exists()


@pytest.mark.parametrize("field", ["short_interest_shares", "float_shares"])
def test_parseable_oversized_shares_are_refused_on_import(
    tmp_path: Path, field: str
) -> None:
    document = copy.deepcopy(_doc())
    document["value"][field] = 10**400
    db = tmp_path / "janus.db"
    result = _import(_write(tmp_path, document), db)
    assert result.exit_code == 2, result.output
    assert field in result.output and "Traceback" not in result.output and not db.exists()


@pytest.mark.parametrize("field", ["short_interest_shares", "float_shares"])
def test_stored_oversized_shares_fail_closed_without_overflow(
    tmp_path: Path, field: str
) -> None:
    document = copy.deepcopy(_doc())
    document.update(id="short_interest:ACME:too-big", raw_hash="sha256:" + "d" * 64)
    document["value"][field] = 10**400
    db = tmp_path / "too-big.db"
    _seed(db, document)
    result = _features(db, "--as-of", AS_OF, "--json")
    assert result.exit_code == 3 and result.stdout == "" and "Traceback" not in result.output
    assert "short_interest:ACME:too-big" in result.output
    with pytest.raises(ShortInterestDataError, match="short_interest:ACME:too-big"):
        short_interest_features(
            [Observation(**document)], entity_id="ACME", as_of=_stamp(AS_OF)
        )


def test_features_refuses_missing_store_without_creating_it(tmp_path: Path) -> None:
    db = tmp_path / "missing.db"
    result = _features(db, "--as-of", AS_OF, "--json")
    assert result.exit_code == 1, result.output
    assert "store_unavailable" in result.output and "no store at" in result.output
    assert "Traceback" not in result.output
    assert not db.exists()


def test_features_is_read_only_over_an_existing_store(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    assert _import(FIXTURE, db).exit_code == 0
    before = db.read_bytes()
    result = _features(db, "--as-of", AS_OF, "--json")
    assert result.exit_code == 0 and db.read_bytes() == before, result.output
