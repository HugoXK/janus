from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.beliefbench import (
    BeliefBenchPackError,
    build_manifest,
    load_pack,
    write_manifest,
)
from janus.eval.registry import (
    RegistryError,
    load_registry,
    render_registry_leaderboard,
    verify_entry,
    verify_registry,
    write_registry_leaderboard,
)

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core/janus/eval/packs/beliefbench_core.json"
HOLDOUT = ROOT / "core/janus/eval/packs/beliefbench_holdout.json"
runner = CliRunner()


def _manifest(tmp_path: Path, pack: Path) -> Path:
    bench = load_pack(pack, allow_holdout=bench_split(pack))
    body = build_manifest(pack, bench, command="pytest")
    target = tmp_path / "manifest.json"
    write_manifest(target, body)
    return target


def bench_split(pack: Path) -> bool:
    return json.loads(pack.read_text(encoding="utf-8")).get("split") == "holdout"


def _registry(tmp_path: Path, *, manifest: Path | None = None) -> Path:
    body = {
        "schema_version": 1,
        "packs": [
            {
                "id": "beliefbench-core-v1",
                "version": "1.0.0",
                "kind": "synthetic",
                "pack": str(CORE),
                "manifest": None if manifest is None else str(manifest),
                "licence": "in-repo authored",
            },
            {
                "id": "beliefbench-holdout-v1",
                "version": "1.0.0",
                "kind": "holdout",
                "pack": str(HOLDOUT),
                "manifest": None,
                "licence": "private holdout",
            },
        ],
    }
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_the_committed_registry_resolves_both_kinds() -> None:
    entries = load_registry(ROOT / "docs/packs/registry.json")

    assert [(entry.id, entry.kind) for entry in entries] == [
        ("beliefbench-core-v1", "synthetic"),
        ("beliefbench-holdout-v1", "holdout"),
    ]
    assert all(entry.pack.exists() for entry in entries)
    assert entries[1].manifest is None


def test_verify_reports_a_missing_manifest_without_scoring_zero(tmp_path: Path) -> None:
    results = verify_registry(load_registry(_registry(tmp_path)))

    assert [result["status"] for result in results] == [
        "manifest_missing",
        "manifest_missing",
    ]
    assert all("scenarios" in result for result in results)
    assert all(result["scenarios"] > 0 for result in results)


def test_a_manifest_makes_the_pack_publishable_and_the_leaderboard_separates_kinds(
    tmp_path: Path,
) -> None:
    manifest = _manifest(tmp_path, CORE)
    results = verify_registry(load_registry(_registry(tmp_path, manifest=manifest)))

    publishable = [result for result in results if result["status"] == "ok"]
    assert [result["id"] for result in publishable] == ["beliefbench-core-v1"]
    text = render_registry_leaderboard(results)

    assert "## synthetic packs" in text
    assert "## holdout packs" in text
    assert "### beliefbench-core-v1 1.0.0" in text
    assert "Excluded: `manifest_missing`" in text
    # Each kind is a separate section; there is no combined score table.
    assert text.index("## synthetic packs") < text.index("## holdout packs")


def test_a_registry_id_that_disagrees_with_the_pack_is_refused(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    body = json.loads(registry.read_text(encoding="utf-8"))
    body["packs"][0]["id"] = "not-the-pack"
    registry.write_text(json.dumps(body), encoding="utf-8")

    results = verify_registry(load_registry(registry))

    assert results[0]["status"] == "refused"
    assert "does not match pack_id" in results[0]["reason"]


def test_real_packs_are_admitted_only_through_the_registry_kind(tmp_path: Path) -> None:
    payload = json.loads(CORE.read_text(encoding="utf-8"))
    payload["pack_id"] = "operator-real-v1"
    payload["provenance"]["authored"] = "operator-supplied"
    pack = tmp_path / "real.json"
    pack.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BeliefBenchPackError, match="allow_external"):
        load_pack(pack)

    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "packs": [
                    {
                        "id": "operator-real-v1",
                        "version": "1.0.0",
                        "kind": "real",
                        "pack": str(pack),
                        "manifest": None,
                        "licence": "operator-supplied, not redistributed",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = verify_entry(load_registry(registry)[0])

    assert result["status"] == "manifest_missing"
    assert result["kind"] == "real"


def test_registry_schema_and_duplicates_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"schema_version": 2, "packs": []}), encoding="utf-8")
    with pytest.raises(RegistryError, match="schema"):
        load_registry(path)

    body = json.loads(_registry(tmp_path).read_text(encoding="utf-8"))
    body["packs"].append(dict(body["packs"][0]))
    path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(RegistryError, match="twice"):
        load_registry(path)


def test_cli_verifies_and_writes_a_registry_leaderboard(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    verify = runner.invoke(app, ["eval", "packs", "verify", "--registry", str(registry), "--json"])
    assert verify.exit_code == 0, verify.output
    assert {row["status"] for row in json.loads(verify.output)} == {"manifest_missing"}

    out = tmp_path / "leaderboard.md"
    build = runner.invoke(
        app, ["eval", "packs", "leaderboard", "--registry", str(registry), "--out", str(out)]
    )
    assert build.exit_code == 0, build.output
    assert "packs=2" in build.output
    assert "excluded: beliefbench-core-v1, beliefbench-holdout-v1" in build.output
    assert out.exists()


def test_cli_requires_a_manifest_when_asked(tmp_path: Path) -> None:
    registry = _registry(tmp_path)

    result = runner.invoke(
        app,
        ["eval", "packs", "verify", "--registry", str(registry), "--require-manifest"],
    )

    assert result.exit_code == 3
    assert "no manifest" in result.output


def test_writer_creates_parent_directories(tmp_path: Path) -> None:
    results = verify_registry(load_registry(_registry(tmp_path)))
    out = tmp_path / "nested" / "leaderboard.md"

    write_registry_leaderboard(out, results)

    assert out.exists()
