"""Research artifact bundle tests (#141).

Each test builds a real snapshot with the existing archive exporter, then checks
that a bundle either reproduces byte-for-byte or fails with a named error.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.analysis.feature_store import FeatureStore
from janus.cli import app
from janus.eval.bundle import (
    BUNDLE_VERSION,
    BundleExistsError,
    InvalidBundleInput,
    StaleBundleInput,
    create_bundle,
    verify_bundle,
)
from janus.mcp.service import JanusService
from janus.memory.models import Observation, ObservationKind
from janus.memory.snapshot_archive import export_snapshot
from janus.memory.store import JanusStore

AS_OF = datetime(2026, 1, 3, tzinfo=timezone.utc)
runner = CliRunner()


def _run_bounded(call, seconds: float = 10.0):
    """Run ``call`` with a deadline so an unguarded FIFO read fails, not hangs.

    ``verify_bundle`` and the CLI open side files directly; if the ``is_file()``
    guards regress, the read blocks forever and takes the whole suite with it.
    """

    out: dict[str, object] = {}

    def target() -> None:
        out["value"] = call()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"{call!r} blocked (FIFO not guarded)"
    return out["value"]


def _snapshot(tmp_path: Path) -> Path:
    store = JanusStore(":memory:")
    for index in range(2):
        store.insert_observation(
            Observation(
                id=f"news-{index}",
                entity_id="ACME",
                kind=ObservationKind.news,
                source="rss",
                published_at=AS_OF - timedelta(days=1),
                value={"title": f"story {index}"},
                raw_hash=f"hash-{index}",
            )
        )
    FeatureStore(store).materialize(
        "ACME",
        AS_OF - timedelta(days=1),
        {"close": 101.5, "rsi_14": 61.0, "feature_version": "v1"},
        source_hash="source-1",
    )
    store.connection.execute(
        "UPDATE feature_value SET computed_at = ?", ((AS_OF - timedelta(days=1)).isoformat(),)
    )
    export_snapshot(store, tmp_path / "snap", as_of=AS_OF, parquet=False)
    return tmp_path / "snap"


def _inputs(tmp_path: Path) -> dict[str, object]:
    model = tmp_path / "model.json"
    model.write_text(
        json.dumps(
            {
                "artifact_id": "logit-2026-01-03",
                "model_version": "logit-v1",
                "created_at": (AS_OF - timedelta(hours=1)).isoformat(),
                "features_hash": "features-hash",
            }
        )
    )
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"brier": 0.12, "n": 40}))
    forecasts = tmp_path / "forecasts.json"
    forecasts.write_text(
        json.dumps(
            [
                {
                    "id": "pred-2",
                    "target": "direction",
                    "as_of": (AS_OF - timedelta(hours=2)).isoformat(),
                    "probability": 0.6,
                },
                {
                    "id": "pred-1",
                    "target": "direction",
                    "as_of": (AS_OF - timedelta(days=1)).isoformat(),
                    "probability": 0.4,
                },
            ]
        )
    )
    return {
        "snapshot_dir": _snapshot(tmp_path),
        "model_path": model,
        "report_path": report,
        "forecasts_path": forecasts,
    }


def _create(inputs: dict[str, object], out: Path) -> None:
    create_bundle(
        out,
        as_of=AS_OF,
        code_version="abc123",
        snapshot_dir=inputs["snapshot_dir"],
        model_path=inputs["model_path"],
        report_path=inputs["report_path"],
        forecasts=json.loads(inputs["forecasts_path"].read_text()),
        commands=["janus review report ACME --as-of 2026-01-03T00:00:00+00:00"],
        notes="fixture",
    )


def _bundle(tmp_path: Path, out_name: str = "bundle") -> Path:
    _create(_inputs(tmp_path), tmp_path / out_name)
    return tmp_path / out_name


def test_bundle_contains_every_role_and_verifies(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    manifest = json.loads((out / "manifest.json").read_text())

    assert manifest["bundle_version"] == BUNDLE_VERSION
    assert manifest["as_of"] == AS_OF.isoformat()
    assert manifest["code_version"] == "abc123"
    assert manifest["model"]["artifact_id"] == "logit-2026-01-03"
    assert manifest["forecasts"]["ids"] == ["pred-1", "pred-2"]
    assert {entry["role"] for entry in manifest["files"]} == {
        "snapshot",
        "model",
        "report",
        "forecasts",
    }
    assert (out / "snapshot" / "manifest.json").exists()
    assert (out / "models" / "logit-2026-01-03.json").exists()

    result = verify_bundle(out)
    assert result.ok is True
    assert result.errors == ()
    assert result.bundle_id == manifest["bundle_id"]
    assert result.files == len(manifest["files"])


def test_two_bundles_from_the_same_inputs_are_identical(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    first = tmp_path / "one"
    second = tmp_path / "two"
    _create(inputs, first)
    _create(inputs, second)

    first_manifest = json.loads((first / "manifest.json").read_text())
    second_manifest = json.loads((second / "manifest.json").read_text())
    assert first_manifest["bundle_id"] == second_manifest["bundle_id"]
    assert first_manifest["files"] == second_manifest["files"]


def test_tampering_with_the_report_is_detected(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    (out / "report.json").write_text(json.dumps({"brier": 0.01, "n": 40}))

    result = verify_bundle(out)
    assert result.ok is False
    assert any(error.startswith("hash mismatch: report.json") for error in result.errors)


def test_verify_rejects_undeclared_file(tmp_path: Path) -> None:
    """#301: a file added after creation must fail verification, not be ignored."""

    out = _bundle(tmp_path)
    assert verify_bundle(out).ok is True

    (out / "claim-report.json").write_text(
        json.dumps({"brier": 0.0, "note": "injected"}), encoding="utf-8"
    )

    result = verify_bundle(out)
    assert result.ok is False
    assert "undeclared file: claim-report.json" in result.errors


def test_verify_rejects_undeclared_file_in_a_subdirectory(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    (out / "models" / "extra.json").write_text("{}", encoding="utf-8")

    result = verify_bundle(out)
    assert result.ok is False
    assert "undeclared file: models/extra.json" in result.errors


def test_verify_reports_directory_entry(tmp_path: Path) -> None:
    """#304: an entry naming a directory is a verdict, never a traceback."""

    out = _bundle(tmp_path)
    manifest_path = out / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append(
        {"path": "snapshot", "role": "snapshot", "sha256": "0" * 64, "bytes": 0}
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = verify_bundle(out)

    assert result.ok is False
    assert "entry is not a file: snapshot" in result.errors

    cli = runner.invoke(app, ["bundle", "verify", str(out)])
    assert cli.exit_code == 1
    assert "entry is not a file: snapshot" in cli.output

    payload = JanusService(JanusStore(":memory:"), bundle_root=out.parent).bundle_verify(str(out))
    assert payload["ok"] is False
    assert "entry is not a file: snapshot" in payload["errors"]

    manifest["files"].pop()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_bundle(out).ok is True


def test_an_undeclared_file_does_not_hide_a_declared_hash_mismatch(tmp_path: Path) -> None:
    """Walking the directory must not turn the digest loop into a weaker check."""

    out = _bundle(tmp_path)
    (out / "report.json").write_text(json.dumps({"brier": 0.01, "n": 40}))
    (out / "claim-report.json").write_text("{}", encoding="utf-8")

    errors = verify_bundle(out).errors
    assert "undeclared file: claim-report.json" in errors
    assert any(error.startswith("hash mismatch: report.json") for error in errors)


def test_a_regular_file_as_out_is_a_bundle_error_not_a_traceback(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    out = tmp_path / "bundle.txt"
    out.write_text("not a directory", encoding="utf-8")

    with pytest.raises(BundleExistsError, match="not a directory"):
        create_bundle(
            out,
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=json.loads(inputs["forecasts_path"].read_text()),
        )
    assert out.read_text(encoding="utf-8") == "not a directory"

    result = runner.invoke(
        app,
        [
            "bundle",
            "create",
            "--out",
            str(out),
            "--snapshot",
            str(inputs["snapshot_dir"]),
            "--as-of",
            AS_OF.isoformat(),
            "--code-version",
            "abc123",
            "--model",
            str(inputs["model_path"]),
            "--report",
            str(inputs["report_path"]),
            "--forecasts",
            str(inputs["forecasts_path"]),
        ],
    )
    assert result.exit_code != 0
    assert "Traceback" not in result.output
    assert "not a directory" in result.output


def test_tampering_with_the_bundle_identity_is_detected(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    manifest_path = out / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["code_version"] = "other-sha"
    manifest_path.write_text(json.dumps(manifest))

    result = verify_bundle(out)
    assert result.ok is False
    assert "bundle id mismatch" in result.errors


def test_verify_rejects_symlink_outside_bundle(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    outside = tmp_path / "outside-report.json"
    outside.write_bytes((out / "report.json").read_bytes())
    (out / "report.json").unlink()
    os.symlink(outside, out / "report.json")

    result = verify_bundle(out)
    assert result.ok is False
    assert any(
        "report.json" in error and str(outside) in error for error in result.errors
    ), f"symlink target not reported: {result.errors}"


def test_entry_behind_a_symlinked_directory_is_refused(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    models = out / "models"
    moved = tmp_path / "moved-models"
    models.rename(moved)
    os.symlink(moved, models)

    result = verify_bundle(out)
    assert result.ok is False
    assert any(error.startswith("entry escapes bundle: models/") for error in result.errors)


def test_missing_files_and_manifest_are_explicit(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    (out / "forecasts.json").unlink()

    result = verify_bundle(out)
    assert result.ok is False
    assert "missing file: forecasts.json" in result.errors

    missing = verify_bundle(tmp_path / "does-not-exist")
    assert missing.ok is False
    assert missing.errors == ("missing manifest.json",)


def test_a_tampered_snapshot_is_detected(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    path = out / "snapshot" / "observations.json"
    path.write_text(path.read_text() + " ")

    result = verify_bundle(out)
    assert result.ok is False
    assert any(error.startswith("snapshot:") for error in result.errors)


def test_forecast_after_as_of_is_a_stale_input(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    forecasts = json.loads(inputs["forecasts_path"].read_text())
    forecasts[0]["as_of"] = (AS_OF + timedelta(seconds=1)).isoformat()

    with pytest.raises(StaleBundleInput, match="after the bundle as_of"):
        create_bundle(
            tmp_path / "bundle",
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=forecasts,
        )


def test_snapshot_as_of_must_match_the_bundle(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)

    with pytest.raises(StaleBundleInput, match="does not match the bundle as_of"):
        create_bundle(
            tmp_path / "bundle",
            as_of=AS_OF + timedelta(days=1),
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=json.loads(inputs["forecasts_path"].read_text()),
        )


def test_non_empty_output_is_refused(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    out = tmp_path / "occupied"
    out.mkdir()
    (out / "keep.txt").write_text("do not overwrite")

    with pytest.raises(BundleExistsError, match="not empty"):
        create_bundle(
            out,
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=json.loads(inputs["forecasts_path"].read_text()),
        )
    assert (out / "keep.txt").read_text() == "do not overwrite"


def test_bad_model_report_and_forecasts_fail_closed(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)

    bad_model = tmp_path / "bad-model.json"
    bad_model.write_text(json.dumps({"model_version": "logit-v1"}))
    with pytest.raises(InvalidBundleInput, match="artifact_id"):
        create_bundle(
            tmp_path / "a",
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=bad_model,
            report_path=inputs["report_path"],
            forecasts=[{"id": "p", "as_of": AS_OF.isoformat(), "probability": 0.5}],
        )

    with pytest.raises(InvalidBundleInput, match="report not found"):
        create_bundle(
            tmp_path / "b",
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=tmp_path / "missing-report.json",
            forecasts=[],
        )

    with pytest.raises(InvalidBundleInput, match="non-empty list"):
        create_bundle(
            tmp_path / "c",
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=[],
        )

    with pytest.raises(InvalidBundleInput, match="duplicate forecast id"):
        create_bundle(
            tmp_path / "d",
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=[
                {"id": "p", "as_of": AS_OF.isoformat(), "probability": 0.5},
                {"id": "p", "as_of": AS_OF.isoformat(), "probability": 0.6},
            ],
        )

    with pytest.raises(InvalidBundleInput, match="outside"):
        create_bundle(
            tmp_path / "e",
            as_of=AS_OF,
            code_version="abc123",
            snapshot_dir=inputs["snapshot_dir"],
            model_path=inputs["model_path"],
            report_path=inputs["report_path"],
            forecasts=[{"id": "p", "as_of": AS_OF.isoformat(), "probability": 1.5}],
        )


def test_cli_creates_and_verifies_a_bundle(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    out = tmp_path / "bundle"

    create_result = runner.invoke(
        app,
        [
            "bundle",
            "create",
            "--out",
            str(out),
            "--snapshot",
            str(inputs["snapshot_dir"]),
            "--as-of",
            AS_OF.isoformat(),
            "--code-version",
            "abc123",
            "--model",
            str(inputs["model_path"]),
            "--report",
            str(inputs["report_path"]),
            "--forecasts",
            str(inputs["forecasts_path"]),
            "--command",
            "janus review report ACME --as-of 2026-01-03T00:00:00+00:00",
            "--json",
        ],
    )
    assert create_result.exit_code == 0, create_result.output
    payload = json.loads(create_result.stdout)
    assert payload["code_version"] == "abc123"
    assert payload["forecasts"] == ["pred-1", "pred-2"]

    verify_result = runner.invoke(app, ["bundle", "verify", str(out), "--json"])
    assert verify_result.exit_code == 0, verify_result.output
    verified = json.loads(verify_result.stdout)
    assert verified["ok"] is True
    assert verified["bundle_id"] == payload["bundle_id"]

    text_result = runner.invoke(app, ["bundle", "verify", str(out)])
    assert text_result.exit_code == 0, text_result.output
    assert "ok bundle=" in text_result.output


def test_cli_verify_failure_exits_one(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    (out / "report.json").write_text("{}")

    result = runner.invoke(app, ["bundle", "verify", str(out)])

    assert result.exit_code == 1
    assert "hash mismatch: report.json" in result.output


def test_cli_naive_as_of_is_rejected_before_creating_anything(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    out = tmp_path / "bundle"

    result = runner.invoke(
        app,
        [
            "bundle",
            "create",
            "--out",
            str(out),
            "--snapshot",
            str(inputs["snapshot_dir"]),
            "--as-of",
            "2026-01-03T00:00:00",
            "--code-version",
            "abc123",
            "--model",
            str(inputs["model_path"]),
            "--report",
            str(inputs["report_path"]),
            "--forecasts",
            str(inputs["forecasts_path"]),
        ],
    )

    assert result.exit_code != 0
    assert "must include a timezone offset" in result.output
    assert not out.exists()


def test_service_verifies_a_bundle(tmp_path: Path) -> None:
    out = _bundle(tmp_path)
    service = JanusService(JanusStore(":memory:"), bundle_root=out.parent)

    payload = service.bundle_verify(str(out))
    assert payload["ok"] is True
    assert payload["files"] > 0

    missing = service.bundle_verify(str(tmp_path / "nope"))
    assert missing["ok"] is False
    assert missing["errors"] == ["missing manifest.json"]


def test_verify_reports_a_directory_in_the_embedded_snapshot(tmp_path: Path) -> None:
    """#304: the nested archive has its own digest loop; it needs the same guard."""

    out = _bundle(tmp_path)
    member = out / "snapshot" / "observations.json"
    member.unlink()
    member.mkdir()

    result = verify_bundle(out)
    assert result.ok is False
    assert "snapshot: entry is not a file: observations.json" in result.errors

    cli = runner.invoke(app, ["bundle", "verify", str(out)])
    assert cli.exit_code == 1
    assert "snapshot: entry is not a file: observations.json" in cli.output

    payload = JanusService(JanusStore(":memory:"), bundle_root=out.parent).bundle_verify(str(out))
    assert payload["ok"] is False
    assert "snapshot: entry is not a file: observations.json" in payload["errors"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo is not available")
def test_verify_reports_a_fifo_in_the_embedded_snapshot(tmp_path: Path) -> None:
    """#304: a FIFO must give a verdict instead of blocking inside open()."""

    out = _bundle(tmp_path)
    member = out / "snapshot" / "observations.json"
    member.unlink()
    os.mkfifo(member)

    result = _run_bounded(lambda: verify_bundle(out))
    assert result.ok is False
    assert "snapshot: entry is not a file: observations.json" in result.errors

    cli = _run_bounded(lambda: runner.invoke(app, ["bundle", "verify", str(out)]))
    assert cli.exit_code == 1
    assert "snapshot: entry is not a file: observations.json" in cli.output

    payload = _run_bounded(
        lambda: JanusService(JanusStore(":memory:"), bundle_root=out.parent).bundle_verify(str(out))
    )
    assert payload["ok"] is False
    assert "snapshot: entry is not a file: observations.json" in payload["errors"]


@pytest.mark.parametrize("name", ["report.json", "forecasts.json"])
def test_verify_reports_a_directory_named_like_a_side_report(
    tmp_path: Path, name: str
) -> None:
    """#304: the top-level report/forecast re-read must not open a directory."""

    out = _bundle(tmp_path)
    member = out / name
    member.unlink()
    member.mkdir()

    result = verify_bundle(out)
    assert result.ok is False
    assert f"entry is not a file: {name}" in result.errors

    cli = runner.invoke(app, ["bundle", "verify", str(out)])
    assert cli.exit_code == 1
    assert f"entry is not a file: {name}" in cli.output

    payload = JanusService(JanusStore(":memory:"), bundle_root=out.parent).bundle_verify(str(out))
    assert payload["ok"] is False
    assert f"entry is not a file: {name}" in payload["errors"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo is not available")
@pytest.mark.parametrize("name", ["report.json", "forecasts.json"])
def test_verify_reports_a_fifo_named_like_a_side_report(tmp_path: Path, name: str) -> None:
    """#304: a FIFO at the same path must give a verdict instead of blocking."""

    out = _bundle(tmp_path)
    member = out / name
    member.unlink()
    os.mkfifo(member)

    result = _run_bounded(lambda: verify_bundle(out))
    assert result.ok is False
    assert f"entry is not a file: {name}" in result.errors

    cli = _run_bounded(lambda: runner.invoke(app, ["bundle", "verify", str(out)]))
    assert cli.exit_code == 1
    assert f"entry is not a file: {name}" in cli.output


@pytest.mark.parametrize("member_path", ["manifest.json", "snapshot/manifest.json"])
def test_verify_reports_a_directory_as_an_archive_manifest(
    tmp_path: Path, member_path: str
) -> None:
    """#304: an archive manifest that is a directory must give a verdict, not raise."""

    out = _bundle(tmp_path)
    member = out / member_path
    member.unlink()
    member.mkdir()

    result = verify_bundle(out)
    assert result.ok is False
    prefix = "snapshot: " if member_path.startswith("snapshot/") else ""
    assert f"{prefix}manifest.json is not a file" in result.errors

    cli = runner.invoke(app, ["bundle", "verify", str(out)])
    assert cli.exit_code == 1
    assert f"{prefix}manifest.json is not a file" in cli.output


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo is not available")
@pytest.mark.parametrize("member_path", ["manifest.json", "snapshot/manifest.json"])
def test_verify_reports_a_fifo_as_an_archive_manifest(
    tmp_path: Path, member_path: str
) -> None:
    """#304: a FIFO at either archive manifest must not block inside open()."""

    out = _bundle(tmp_path)
    member = out / member_path
    member.unlink()
    os.mkfifo(member)

    result = _run_bounded(lambda: verify_bundle(out))
    assert result.ok is False
    prefix = "snapshot: " if member_path.startswith("snapshot/") else ""
    assert f"{prefix}manifest.json is not a file" in result.errors

    cli = _run_bounded(lambda: runner.invoke(app, ["bundle", "verify", str(out)]))
    assert cli.exit_code == 1
    assert f"{prefix}manifest.json is not a file" in cli.output
