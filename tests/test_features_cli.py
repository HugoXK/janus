"""CLI surface for the point-in-time feature store (#36).

Covers ``janus features materialize|show|history``: the as-of cut, the loud
re-materialization conflict, the typed exit codes, and byte-stable JSON. The
store's own semantics are pinned in ``tests/test_features.py``; here only the
command layer is under test.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.memory.store import JanusStore

runner = CliRunner()

T0 = datetime(2026, 1, 15, tzinfo=timezone.utc)
T1 = datetime(2026, 2, 15, tzinfo=timezone.utc)
T0_ISO = "2026-01-15T00:00:00+00:00"
T1_ISO = "2026-02-15T00:00:00+00:00"


def _db(tmp_path: Path) -> str:
    return str(tmp_path / "janus.db")


def _features_file(tmp_path: Path, name: str, values: dict) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(values), encoding="utf-8")
    return path


def _materialize(
    db: str,
    tmp_path: Path,
    *,
    values: dict | None = None,
    as_of: str = T0_ISO,
    version: str = "v1",
    source_hash: str = "src-1",
    allow_revision: bool = False,
    payload_name: str = "values.json",
) -> "object":
    path = _features_file(tmp_path, payload_name, values or {"close": 100.0})
    args = [
        "features", "materialize",
        "--entity-id", "ACME",
        "--as-of", as_of,
        "--features", str(path),
        "--version", version,
        "--source-hash", source_hash,
        "--db", db,
        "--json",
    ]
    if allow_revision:
        args.append("--allow-revision")
    return runner.invoke(app, args)


def _row_count(db: str) -> int:
    store = JanusStore(db)
    with store.locked():
        return store.connection.execute("SELECT COUNT(*) FROM feature_value").fetchone()[0]


def test_materialize_is_idempotent_and_reports_hashes(tmp_path: Path) -> None:
    """AC1: same values twice -> same features_hash, same row count, exit 0."""

    db = _db(tmp_path)
    first = _materialize(db, tmp_path)
    assert first.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert set(payload) == {
        "as_of",
        "version",
        "features_hash",
        "source_hash",
        "computed_at",
    }
    assert payload["version"] == "v1"
    assert payload["source_hash"] == "src-1"
    before = _row_count(db)

    second = _materialize(db, tmp_path)
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["features_hash"] == payload["features_hash"]
    assert _row_count(db) == before


def test_conflict_is_loud_and_leaves_the_old_vector_in_place(tmp_path: Path) -> None:
    """AC2: changed values without --allow-revision exit 1 and never overwrite."""

    db = _db(tmp_path)
    first = _materialize(db, tmp_path)
    assert first.exit_code == 0, first.output
    old_hash = json.loads(first.stdout)["features_hash"]

    changed = _materialize(db, tmp_path, values={"close": 101.0})
    assert changed.exit_code == 1
    assert "ACME" in changed.output
    assert T0.isoformat() in changed.output
    assert "v1" in changed.output

    shown = runner.invoke(
        app,
        [
            "features", "show",
            "--entity-id", "ACME",
            "--as-of", T0_ISO,
            "--db", db,
            "--json",
        ],
    )
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.stdout)["features_hash"] == old_hash
    assert json.loads(shown.stdout)["features"]["close"] == 100.0


def test_allow_revision_overwrites_explicitly(tmp_path: Path) -> None:
    """AC3: --allow-revision writes a new hash and show reads the new value."""

    db = _db(tmp_path)
    first = _materialize(db, tmp_path)
    assert first.exit_code == 0, first.output

    revised = _materialize(db, tmp_path, values={"close": 101.0}, allow_revision=True)
    assert revised.exit_code == 0, revised.output
    assert json.loads(revised.stdout)["features_hash"] != json.loads(first.stdout)["features_hash"]

    shown = runner.invoke(
        app,
        [
            "features", "show",
            "--entity-id", "ACME",
            "--as-of", T0_ISO,
            "--db", db,
            "--json",
        ],
    )
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.stdout)["features"]["close"] == 101.0


def test_show_prints_the_identity_of_the_vector(tmp_path: Path) -> None:
    """AC4: show prints features_hash, source_hash and the as-of stamp."""

    db = _db(tmp_path)
    assert _materialize(db, tmp_path).exit_code == 0

    result = runner.invoke(
        app,
        ["features", "show", "--entity-id", "ACME", "--as-of", T0_ISO, "--db", db],
    )
    assert result.exit_code == 0, result.output
    assert "features_hash" in result.output
    assert "source_hash" in result.output
    assert "src-1" in result.output
    assert T0_ISO in result.output


def test_show_refuses_an_unknown_entity_or_name(tmp_path: Path) -> None:
    """AC4: a miss is exit 1 with ``not found``, never an empty dict."""

    db = _db(tmp_path)
    assert _materialize(db, tmp_path).exit_code == 0

    entity = runner.invoke(
        app,
        ["features", "show", "--entity-id", "UNKNOWN", "--as-of", T0_ISO, "--db", db],
    )
    assert entity.exit_code == 1
    assert "not found" in entity.output
    assert "{}" not in entity.output

    name = runner.invoke(
        app,
        [
            "features", "show", "--entity-id", "ACME", "--as-of", T0_ISO,
            "--names", "close,missing", "--db", db,
        ],
    )
    assert name.exit_code == 1
    assert "not found" in name.output
    assert "missing" in name.output


def test_history_cuts_at_as_of_and_is_byte_stable(tmp_path: Path) -> None:
    """AC5: history --as-of T returns only rows at or before T, stable order."""

    db = _db(tmp_path)
    assert _materialize(db, tmp_path, as_of=T0_ISO, values={"close": 100.0}).exit_code == 0
    assert (
        _materialize(
            db, tmp_path, as_of=T1_ISO, values={"close": 110.0}, payload_name="v2.json"
        ).exit_code
        == 0
    )

    args = [
        "features", "history",
        "--entity-id", "ACME",
        "--name", "close",
        "--as-of", T1_ISO,
        "--db", db,
        "--json",
    ]
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    rows = json.loads(first.stdout)
    assert [row["as_of"] for row in rows] == [T1.isoformat(), T0.isoformat()]
    assert rows[0]["value"] == 110.0

    # The cut excludes the later row; the earlier one remains.
    cut = runner.invoke(
        app,
        [
            "features", "history",
            "--entity-id", "ACME",
            "--name", "close",
            "--as-of", "2026-01-31T00:00:00+00:00",
            "--db", db,
            "--json",
        ],
    )
    assert cut.exit_code == 0, cut.output
    assert [row["as_of"] for row in json.loads(cut.stdout)] == [T0.isoformat()]

    second = runner.invoke(app, args)
    assert second.stdout == first.stdout


def test_history_before_every_row_is_not_found(tmp_path: Path) -> None:
    """AC6: an empty cut is exit 1, not an empty list and not 0."""

    db = _db(tmp_path)
    assert _materialize(db, tmp_path, as_of=T0_ISO).exit_code == 0

    result = runner.invoke(
        app,
        [
            "features", "history",
            "--entity-id", "ACME",
            "--name", "close",
            "--as-of", "2025-01-01T00:00:00+00:00",
            "--db", db,
            "--json",
        ],
    )
    assert result.exit_code == 1
    assert "not found" in result.output
    assert "[]" not in result.stdout


def test_argument_validation_exit_codes(tmp_path: Path) -> None:
    """AC7: naive --as-of is 2, unknown --version is 1, bad --features is 2."""

    db = _db(tmp_path)
    naive = runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "ACME",
            "--as-of", "2026-01-15",
            "--features", str(_features_file(tmp_path, "v.json", {"close": 1.0})),
            "--db", db,
        ],
    )
    assert naive.exit_code == 2
    assert "must include a timezone offset" in naive.output

    assert _materialize(db, tmp_path).exit_code == 0
    unknown_version = runner.invoke(
        app,
        [
            "features", "show", "--entity-id", "ACME", "--as-of", T0_ISO,
            "--version", "v9", "--db", db,
        ],
    )
    assert unknown_version.exit_code == 1
    assert "v9" in unknown_version.output

    missing = runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "ACME",
            "--as-of", T0_ISO,
            "--features", str(tmp_path / "absent.json"),
            "--db", db,
        ],
    )
    assert missing.exit_code == 2

    malformed = tmp_path / "bad.json"
    malformed.write_text("{not json", encoding="utf-8")
    invalid = runner.invoke(
        app,
        [
            "features", "materialize",
            "--entity-id", "ACME",
            "--as-of", T0_ISO,
            "--features", str(malformed),
            "--db", db,
        ],
    )
    assert invalid.exit_code == 2


def test_snapshot_reports_source_hash_and_history_honours_the_cut(tmp_path: Path) -> None:
    """AC1/AC5 at the store layer: snapshot() carries source_hash."""

    store = JanusStore(tmp_path / "store.db")
    features = FeatureStore(store)
    features.materialize("ACME", T0, {"close": 100.0}, source_hash="src-9")
    features.materialize("ACME", T1, {"close": 110.0}, source_hash="src-10")

    snapshot = features.snapshot("ACME", T1)
    assert snapshot is not None
    assert snapshot["source_hash"] == "src-10"
    assert snapshot["features_hash"]

    rows = features.history("ACME", "close", as_of=T0)
    assert [row["value"] for row in rows] == [100.0]


def test_allow_revision_drops_a_name_the_new_payload_omitted(tmp_path: Path) -> None:
    """A revision must not leave a stale row behind to disagree with the hash."""

    db = _db(tmp_path)
    first = _materialize(
        db, tmp_path, values={"close": 100.0, "rsi_14": 50.0}, source_hash="src-1"
    )
    assert first.exit_code == 0, first.output

    revised = _materialize(
        db,
        tmp_path,
        values={"close": 101.0},
        source_hash="src-2",
        allow_revision=True,
        payload_name="revised.json",
    )
    assert revised.exit_code == 0, revised.output
    revised_payload = json.loads(revised.stdout)

    shown = runner.invoke(
        app,
        [
            "features", "show",
            "--entity-id", "ACME",
            "--as-of", T0_ISO,
            "--db", db,
            "--json",
        ],
    )
    assert shown.exit_code == 0, shown.output
    payload = json.loads(shown.stdout)
    assert payload["features"] == {"close": 101.0}
    assert payload["features_hash"] == revised_payload["features_hash"]
    assert payload["source_hash"] == "src-2"
