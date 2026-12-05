from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from janus.analysis.feature_store import FeatureStore
from janus.memory.models import Observation, ObservationKind
from janus.memory.snapshot_archive import (
    export_snapshot,
    import_snapshot,
    verify_snapshot,
)
from janus.memory.store import JanusStore


def _seed() -> JanusStore:
    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 2, tzinfo=timezone.utc)
    for index in range(2):
        store.insert_observation(
            Observation(
                id=f"news-{index}",
                entity_id="ACME",
                kind=ObservationKind.news,
                source="rss",
                published_at=as_of,
                value={"title": f"story {index}"},
                raw_hash=f"hash-{index}",
            )
        )
    store.insert_observation(
        Observation(
            id="future",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=datetime(2026, 3, 1, tzinfo=timezone.utc),
            value={"title": "future"},
            raw_hash="future",
        )
    )
    FeatureStore(store).materialize(
        "ACME",
        as_of,
        {"close": 101.5, "rsi_14": 61.0, "feature_version": "v1"},
        source_hash="source-1",
    )
    # Fixture features are materialized "now"; pin their knowledge time to the
    # fixture date so an as-of freeze in 2026 is allowed to include them.
    store.connection.execute(
        "UPDATE feature_value SET computed_at = ?", (as_of.isoformat(),)
    )
    return store


def test_export_manifest_and_verify(tmp_path) -> None:
    store = _seed()
    as_of = datetime(2026, 1, 3, tzinfo=timezone.utc)
    manifest = export_snapshot(store, tmp_path / "snap", as_of=as_of)

    assert manifest["counts"] == {"observations": 2, "features": 2}
    assert manifest["lineage"]["as_of"].startswith("2026-01-03")
    assert "observations.json" in manifest["files"]
    assert "features.json" in manifest["files"]
    verified = verify_snapshot(tmp_path / "snap")
    assert verified.ok is True
    # The lineage timestamp comes from the same read as the hash.
    assert verified.as_of == manifest["as_of"]

    observations = json.loads((tmp_path / "snap" / "observations.json").read_text())
    assert {row["id"] for row in observations} == {"news-0", "news-1"}


def test_tampering_is_detected(tmp_path) -> None:
    store = _seed()
    export_snapshot(store, tmp_path / "snap", as_of=datetime(2026, 1, 3, tzinfo=timezone.utc))
    path = tmp_path / "snap" / "observations.json"
    path.write_text(path.read_text() + " ")

    result = verify_snapshot(tmp_path / "snap")
    assert result.ok is False
    assert any("hash mismatch" in error for error in result.errors)
    with pytest.raises(ValueError, match="verification failed"):
        import_snapshot(JanusStore(":memory:"), tmp_path / "snap")


def test_import_round_trips_observations_and_features(tmp_path) -> None:
    source = _seed()
    as_of = datetime(2026, 1, 2, tzinfo=timezone.utc)
    export_snapshot(source, tmp_path / "snap", as_of=as_of)

    target = JanusStore(":memory:")
    counts = import_snapshot(target, tmp_path / "snap")

    assert counts == {"observations": 2, "features": 2}
    assert target.get_observation("news-0") is not None
    assert target.get_observation("future") is None
    assert FeatureStore(target).get("ACME", as_of) == FeatureStore(source).get(
        "ACME", as_of
    )
    original_hash = source.connection.execute(
        "SELECT DISTINCT features_hash FROM feature_value"
    ).fetchone()[0]
    restored_hash = target.connection.execute(
        "SELECT DISTINCT features_hash FROM feature_value"
    ).fetchone()[0]
    assert restored_hash == original_hash


def test_missing_manifest_is_explicit(tmp_path) -> None:
    result = verify_snapshot(tmp_path / "missing")
    assert result.ok is False
    assert result.errors == ("missing manifest.json",)


def test_archive_cli_export_and_verify(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    path = tmp_path / "janus.db"
    store = JanusStore(path)
    as_of = datetime(2026, 1, 2, tzinfo=timezone.utc)
    store.insert_observation(
        Observation(
            id="news",
            entity_id="ACME",
            kind=ObservationKind.news,
            source="rss",
            published_at=as_of,
            value={"title": "story"},
            raw_hash="hash",
        )
    )
    monkeypatch.setenv("JANUS_DB", str(path))
    runner = CliRunner()

    exported = runner.invoke(
        app,
        [
            "archive",
            "export",
            "--out",
            str(tmp_path / "snap"),
            "--as-of",
            as_of.isoformat(),
            "--no-parquet",
        ],
    )
    assert exported.exit_code == 0, exported.output

    verified = runner.invoke(
        app, ["archive", "verify", str(tmp_path / "snap"), "--json"]
    )
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.output)["ok"] is True


def _rewrite_manifest(target, manifest):
    content = {
        key: manifest[key]
        for key in ("archive_version", "as_of", "lineage", "counts", "files")
        if key in manifest
    }
    manifest["snapshot_hash"] = hashlib.sha256(
        json.dumps(
            content, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
    ).hexdigest()
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_features_computed_after_as_of_are_excluded(tmp_path) -> None:
    store = _seed()
    store.connection.execute(
        """
        INSERT INTO feature_value
        (entity_id, as_of, name, version, value, features_hash, source_hash, computed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "ACME",
            "2026-01-02T00:00:00+00:00",
            "leaked",
            "v1",
            json.dumps(1.0),
            "leak-hash",
            "leak-source",
            "2099-01-01T00:00:00+00:00",
        ),
    )
    target = tmp_path / "snap"
    export_snapshot(store, target, as_of=datetime(2026, 1, 3, tzinfo=timezone.utc))
    features = json.loads((target / "features.json").read_text())
    assert all(row["computed_at"] <= "2026-01-03" for row in features)
    assert not any(row["name"] == "leaked" for row in features)


def test_manifest_missing_required_entry_is_rejected(tmp_path) -> None:
    store = _seed()
    target = tmp_path / "snap"
    export_snapshot(store, target, as_of=datetime(2026, 1, 3, tzinfo=timezone.utc))
    manifest = json.loads((target / "manifest.json").read_text())
    manifest["files"].pop("features.json")
    _rewrite_manifest(target, manifest)

    result = verify_snapshot(target)
    assert result.ok is False
    assert any("required entries" in error for error in result.errors)
    with pytest.raises(ValueError, match="manifest missing"):
        import_snapshot(JanusStore(":memory:"), target)


def test_manifest_unknown_or_traversal_entry_is_rejected(tmp_path) -> None:
    store = _seed()
    target = tmp_path / "snap"
    export_snapshot(store, target, as_of=datetime(2026, 1, 3, tzinfo=timezone.utc))
    manifest = json.loads((target / "manifest.json").read_text())
    manifest["files"]["../escape.json"] = {"sha256": "0" * 64, "bytes": 1, "rows": None}
    _rewrite_manifest(target, manifest)

    result = verify_snapshot(target)
    assert result.ok is False
    assert any("unknown manifest entries" in error for error in result.errors)


def _archive_without_as_of(tmp_path, name: str = "snap"):
    store = _seed()
    target = tmp_path / name
    export_snapshot(
        store, target, as_of=datetime(2026, 1, 3, tzinfo=timezone.utc), parquet=False
    )
    manifest = json.loads((target / "manifest.json").read_text())
    manifest.pop("as_of", None)
    _rewrite_manifest(target, manifest)
    return target


def test_verify_names_a_missing_as_of_instead_of_a_bare_ok(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app
    from janus.memory.snapshot_archive import missing_as_of_error

    target = _archive_without_as_of(tmp_path)
    result = verify_snapshot(target)
    assert result.ok is True
    assert result.as_of == ""
    assert result.as_of_present is False
    assert result.to_dict()["as_of_present"] is False

    runner = CliRunner()
    text = runner.invoke(app, ["archive", "verify", str(target)])
    assert text.exit_code == 0, text.output
    assert "as_of=missing (byte integrity only)" in text.output
    assert text.output.strip().startswith("ok snapshot=")

    strict = runner.invoke(app, ["archive", "verify", str(target), "--require-as-of"])
    assert strict.exit_code == 1
    assert missing_as_of_error(target) in strict.output

    # The point-in-time refusal is one string: eval prints the same line. The
    # default pack loads, so the next thing eval reads is the archive.
    eval_run = runner.invoke(
        app, ["eval", "beliefbench", "--snapshot", str(target)]
    )
    assert eval_run.exit_code == 1
    strict_line = next(
        line for line in strict.output.splitlines() if "has no as_of" in line
    )
    eval_line = next(
        line for line in eval_run.output.splitlines() if "has no as_of" in line
    )
    assert strict_line == eval_line == missing_as_of_error(target)


def test_verify_text_keeps_the_as_of_when_present(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    store = _seed()
    target = tmp_path / "snap"
    as_of = datetime(2026, 1, 3, tzinfo=timezone.utc)
    manifest = export_snapshot(store, target, as_of=as_of, parquet=False)

    result = verify_snapshot(target)
    assert result.ok is True
    assert result.as_of_present is True
    assert result.to_dict()["as_of_present"] is True

    text = CliRunner().invoke(app, ["archive", "verify", str(target)])
    assert text.exit_code == 0, text.output
    assert text.output.strip() == (
        f"ok snapshot={manifest['snapshot_hash'][:12]} as_of={manifest['as_of']}"
    )


def test_json_usage_error_is_decided_before_the_snapshot_is_read(tmp_path) -> None:
    from typer.testing import CliRunner

    from janus.cli import app

    # A directory with no manifest: reading it would report a data error.
    broken = tmp_path / "broken"
    broken.mkdir()
    run = CliRunner().invoke(
        app, ["eval", "beliefbench", "--snapshot", str(broken), "--json"]
    )
    assert run.exit_code == 2, run.output
    assert "--json requires --manifest" in run.output
    assert "snapshot verification failed" not in run.output


def test_docs_state_the_two_answers() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    data_model = (root / "docs" / "DATA_MODEL.md").read_text(encoding="utf-8")
    assert "as_of=missing" in data_model
    assert "--require-as-of" in data_model
    assert "byte integrity" in data_model
    bench = (root / "docs" / "BELIEFBENCH.md").read_text(encoding="utf-8")
    assert "--require-as-of" in bench


@pytest.mark.parametrize("payload", [[], None, "x"])
def test_non_object_manifest_is_a_verdict_not_a_crash(tmp_path, payload) -> None:
    """#345: a JSON-valid but non-object manifest gets a named reason."""

    target = tmp_path / "snap"
    target.mkdir()
    (target / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    result = verify_snapshot(target)

    assert result.ok is False
    assert result.errors == ("invalid manifest: manifest must be an object",)
    assert result.snapshot_hash == ""


def test_non_object_entry_is_skipped_and_named(tmp_path) -> None:
    """#345: an entry value that is not an object is reported, not raised.

    Both entries are non-object and both files exist, so the old code reached
    ``meta.get`` and raised AttributeError; now each is a named error and the
    rest of the verification still runs.
    """

    store = _seed()
    target = tmp_path / "snap"
    export_snapshot(
        store, target, as_of=datetime(2026, 1, 3, tzinfo=timezone.utc), parquet=False
    )
    manifest = json.loads((target / "manifest.json").read_text())
    manifest["files"]["observations.json"] = 5
    manifest["files"]["features.json"] = 5
    _rewrite_manifest(target, manifest)

    result = verify_snapshot(target)

    assert result.ok is False
    assert "invalid manifest: entry observations.json must be an object" in result.errors
    assert "invalid manifest: entry features.json must be an object" in result.errors


def test_cli_reports_a_non_object_manifest_without_a_traceback(tmp_path) -> None:
    """#345: the CLI answers with exit 1 and the reason, not a traceback."""

    from typer.testing import CliRunner

    from janus.cli import app

    target = tmp_path / "snap"
    target.mkdir()
    (target / "manifest.json").write_text("[]", encoding="utf-8")

    result = CliRunner().invoke(app, ["archive", "verify", str(target), "--json"])

    assert result.exit_code == 1
    # A clean exit-1 is fine; a traceback (or any other exception) is not.
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "manifest must be an object" in result.output
    assert "Traceback" not in result.output


def test_service_bundle_verify_returns_a_verdict_for_a_non_object_manifest(tmp_path) -> None:
    """#345: the MCP call surface returns ``ok=False`` instead of raising."""

    from janus.mcp.service import JanusService

    target = tmp_path / "bundle"
    target.mkdir()
    (target / "manifest.json").write_text("null", encoding="utf-8")

    service = JanusService(JanusStore(":memory:"), bundle_root=tmp_path)
    answer = service.bundle_verify(str(target))

    assert answer["ok"] is False
    assert any("manifest must be an object" in error for error in answer["errors"])
