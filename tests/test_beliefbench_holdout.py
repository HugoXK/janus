"""The dev/holdout split: hidden packs, the digest lock, and overlap.

A benchmark whose questions can be tuned between runs measures nothing. These
tests pin the three things that make the split real: a holdout pack is refused
unless it is asked for, its file bytes are pinned to ``HOLDOUT.sha256`` so an
edit is a visible digest diff, and no question may sit on both sides.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.beliefbench import (
    HOLDOUT_OVERLAP,
    HOLDOUT_SUBSET_RULE,
    MANIFEST_SCHEMA_VERSION,
    SUBSET_RULE,
    BenchmarkReport,
    BeliefBench,
    BeliefBenchPackError,
    build_manifest,
    contamination_report,
    load_pack,
    pack_coverage,
    pack_sha256,
    verify_holdout_digest,
)

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "core" / "janus" / "eval" / "packs" / "beliefbench_core.json"
HOLDOUT = ROOT / "core" / "janus" / "eval" / "packs" / "beliefbench_holdout.json"
DIGEST = ROOT / "core" / "janus" / "eval" / "packs" / "HOLDOUT.sha256"

runner = CliRunner()


def _digest_line(path: Path) -> str:
    return f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"


def _copy_pair(tmp_path: Path) -> tuple[Path, Path]:
    """A dev/holdout pair in a scratch directory, digest already written."""

    dev = tmp_path / "beliefbench_core.json"
    holdout = tmp_path / "beliefbench_holdout.json"
    shutil.copyfile(PACK, dev)
    shutil.copyfile(HOLDOUT, holdout)
    (tmp_path / "HOLDOUT.sha256").write_text(_digest_line(holdout), encoding="utf-8")
    return dev, holdout


def _payload(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _scenarios(path: Path) -> list[dict]:
    return _payload(path)["scenarios"]


# The split contract ---------------------------------------------------------


def test_holdout_pack_is_refused_without_the_flag() -> None:
    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(HOLDOUT)

    assert "holdout pack requires --allow-holdout" in str(error.value)


def test_holdout_pack_loads_with_the_flag_and_keeps_its_identity() -> None:
    bench = load_pack(HOLDOUT, allow_holdout=True)

    assert bench.split == "holdout"
    assert bench.version == "1.0.0"
    assert bench.pack_id == _payload(HOLDOUT)["pack_id"]
    assert len(bench) >= 12


def test_committed_dev_pack_defaults_to_the_dev_split() -> None:
    bench = load_pack(PACK)

    assert bench.split == "dev"
    assert bench.version == "1.0.0"


def test_pack_without_a_version_is_refused_rather_than_defaulted(tmp_path) -> None:
    payload = _payload(PACK)
    payload.pop("version")
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    assert "version" in str(error.value)


def test_unknown_split_is_refused_by_name(tmp_path) -> None:
    payload = _payload(PACK)
    payload["split"] = "test"
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    assert "split" in str(error.value)
    assert "test" in str(error.value)


def test_coverage_counts_by_split() -> None:
    dev = load_pack(PACK)
    holdout = load_pack(HOLDOUT, allow_holdout=True)

    assert pack_coverage(dev)["split"] == "dev"
    assert pack_coverage(holdout)["split"] == "holdout"


def test_a_holdout_pack_is_small_and_still_loads(tmp_path) -> None:
    """The coverage rule measures the corpus, not a hidden sample."""

    payload = _payload(HOLDOUT)
    assert len(payload["scenarios"]) < 100

    bench = load_pack(HOLDOUT, allow_holdout=True)
    assert len(bench) == len(payload["scenarios"])


def test_a_duplicate_triple_is_refused_on_a_holdout_pack(tmp_path) -> None:
    """The coverage exemption must not take the duplicate rule with it."""

    payload = _payload(HOLDOUT)
    original = payload["scenarios"][0]
    duplicate = dict(original)
    duplicate["id"] = "bb-holdout-copy"
    # Same entity, as_of and question modulo whitespace and case.
    duplicate["question"] = "  " + original["question"].upper() + "  "
    payload["scenarios"].append(duplicate)
    path = tmp_path / "beliefbench_holdout.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path, allow_holdout=True)

    message = str(error.value)
    assert original["id"] in message
    assert "bb-holdout-copy" in message
    assert "(entity, as_of, normalized question)" in message


def test_cli_refuses_a_holdout_with_a_duplicate_triple(tmp_path) -> None:
    """The reported defect: a duplicated holdout scenario must not score."""

    _, holdout = _copy_pair(tmp_path)
    payload = _payload(holdout)
    duplicate = dict(payload["scenarios"][0])
    duplicate["id"] = "bb-holdout-copy"
    payload["scenarios"].append(duplicate)
    holdout.write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "HOLDOUT.sha256").write_text(_digest_line(holdout), encoding="utf-8")
    manifest = tmp_path / "manifest.json"

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(holdout),
            "--allow-holdout",
            "--manifest",
            str(manifest),
            "--json",
        ],
    )

    assert result.exit_code == 1
    assert "bb-holdout-copy" in result.output
    assert not manifest.exists()
    assert "baselines" not in result.output


def test_report_carries_the_pack_identity() -> None:
    bench = load_pack(HOLDOUT, allow_holdout=True)
    report = bench.run(lambda scenario: __import__("janus.eval.beliefbench", fromlist=["ScenarioResult"]).ScenarioResult(scenario.id, 0.5, 1.0))

    assert isinstance(report, BenchmarkReport)
    assert report.pack_id == bench.pack_id
    assert report.version == "1.0.0"
    assert report.split == "holdout"
    payload = report.to_dict()
    assert payload["pack_id"] == bench.pack_id
    assert payload["version"] == "1.0.0"
    assert payload["split"] == "holdout"


# The digest lock ------------------------------------------------------------


def test_committed_holdout_matches_its_pinned_digest() -> None:
    assert DIGEST.read_text(encoding="utf-8").strip().split()[0] == pack_sha256(HOLDOUT)
    assert verify_holdout_digest(HOLDOUT) == pack_sha256(HOLDOUT)


def test_one_changed_byte_fails_the_digest(tmp_path) -> None:
    _, holdout = _copy_pair(tmp_path)
    original = holdout.read_text(encoding="utf-8")
    holdout.write_text(original.replace("2025Q1", "2025Q2", 1), encoding="utf-8")

    with pytest.raises(BeliefBenchPackError) as error:
        verify_holdout_digest(holdout)

    assert "holdout digest mismatch" in str(error.value)


def test_a_missing_digest_file_is_named(tmp_path) -> None:
    holdout = tmp_path / "beliefbench_holdout.json"
    shutil.copyfile(HOLDOUT, holdout)

    with pytest.raises(BeliefBenchPackError) as error:
        verify_holdout_digest(holdout)

    assert "HOLDOUT.sha256" in str(error.value)


def test_a_bare_single_line_digest_is_accepted(tmp_path) -> None:
    _, holdout = _copy_pair(tmp_path)
    (tmp_path / "HOLDOUT.sha256").write_text(pack_sha256(holdout) + "\n", encoding="utf-8")

    assert verify_holdout_digest(holdout) == pack_sha256(holdout)


def test_cli_refuses_a_tampered_holdout_before_running_baselines(tmp_path) -> None:
    dev, holdout = _copy_pair(tmp_path)
    original = holdout.read_text(encoding="utf-8")
    holdout.write_text(original.replace("2025Q1", "2025Q2", 1), encoding="utf-8")
    manifest = tmp_path / "manifest.json"

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(holdout),
            "--allow-holdout",
            "--dev-pack",
            str(dev),
            "--manifest",
            str(manifest),
            "--json",
        ],
    )

    assert result.exit_code == 1
    assert "holdout digest mismatch" in result.output
    assert not manifest.exists()
    assert "baselines" not in result.output


def test_cli_accepts_an_edit_that_updates_the_digest(tmp_path) -> None:
    """An edit is allowed as long as it leaves a visible digest diff."""

    dev, holdout = _copy_pair(tmp_path)
    original = holdout.read_text(encoding="utf-8")
    holdout.write_text(original.replace("2025Q1", "2025Q2", 1), encoding="utf-8")
    (tmp_path / "HOLDOUT.sha256").write_text(_digest_line(holdout), encoding="utf-8")
    manifest = tmp_path / "manifest.json"

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(holdout),
            "--allow-holdout",
            "--dev-pack",
            str(dev),
            "--manifest",
            str(manifest),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["holdout_digest_verified"] is True


# Overlap between the two sides ---------------------------------------------


def test_committed_packs_share_no_question() -> None:
    dev = load_pack(PACK)
    holdout = load_pack(HOLDOUT, allow_holdout=True)

    assert contamination_report(holdout, holdout=dev) == []


def test_one_shared_question_is_one_hit_naming_both_ids(tmp_path) -> None:
    dev_payload = _payload(PACK)
    holdout_payload = _payload(HOLDOUT)
    leaked = dict(dev_payload["scenarios"][0])
    leaked["id"] = "bb-holdout-leak"
    # Same entity, as_of and question, so only the id differs.
    holdout_payload["scenarios"].append(leaked)

    dev_path = tmp_path / "dev.json"
    holdout_path = tmp_path / "holdout.json"
    dev_path.write_text(json.dumps(dev_payload), encoding="utf-8")
    holdout_path.write_text(json.dumps(holdout_payload), encoding="utf-8")

    bench = BeliefBench(pack_id=holdout_payload["pack_id"])
    from janus.eval.beliefbench import Scenario

    for item in holdout_payload["scenarios"]:
        bench.add(Scenario.from_dict(item))
    dev = BeliefBench(pack_id=dev_payload["pack_id"])
    for item in dev_payload["scenarios"]:
        dev.add(Scenario.from_dict(item))

    hits = contamination_report(bench, holdout=dev)

    assert len(hits) == 1
    assert hits[0].condition == HOLDOUT_OVERLAP
    assert dev_payload["scenarios"][0]["id"] in hits[0].field
    assert "bb-holdout-leak" in hits[0].field


def test_question_whitespace_and_case_do_not_hide_an_overlap() -> None:
    dev_payload = _payload(PACK)
    holdout_payload = _payload(HOLDOUT)
    leaked = dict(dev_payload["scenarios"][0])
    leaked["id"] = "bb-holdout-leak"
    leaked["question"] = "  " + leaked["question"].upper() + "  "
    holdout_payload["scenarios"].append(leaked)

    from janus.eval.beliefbench import Scenario

    bench = BeliefBench(pack_id=holdout_payload["pack_id"])
    for item in holdout_payload["scenarios"]:
        bench.add(Scenario.from_dict(item))
    dev = BeliefBench(pack_id=dev_payload["pack_id"])
    for item in dev_payload["scenarios"]:
        dev.add(Scenario.from_dict(item))

    assert len(contamination_report(bench, holdout=dev)) == 1


def test_require_clean_turns_a_cross_pack_hit_into_exit_1(tmp_path) -> None:
    dev, holdout = _copy_pair(tmp_path)
    payload = _payload(holdout)
    leaked = dict(_payload(PACK)["scenarios"][0])
    leaked["id"] = "bb-holdout-leak"
    payload["scenarios"].append(leaked)
    holdout.write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "HOLDOUT.sha256").write_text(_digest_line(holdout), encoding="utf-8")
    manifest = tmp_path / "manifest.json"

    base = [
        "eval",
        "beliefbench",
        "--pack",
        str(holdout),
        "--allow-holdout",
        "--dev-pack",
        str(dev),
        "--manifest",
        str(manifest),
        "--json",
    ]

    without = runner.invoke(app, base)
    assert without.exit_code == 0, without.output
    printed = json.loads(without.stdout)["contamination"]
    assert [hit["condition"] for hit in printed] == [HOLDOUT_OVERLAP]

    with_flag = runner.invoke(app, base + ["--require-clean"])
    assert with_flag.exit_code == 1
    assert HOLDOUT_OVERLAP in with_flag.output


# The manifest ---------------------------------------------------------------


def test_dev_manifest_records_the_split_and_never_claims_a_digest(tmp_path) -> None:
    manifest = tmp_path / "manifest.json"
    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(PACK),
            "--manifest",
            str(manifest),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    record = json.loads(manifest.read_text(encoding="utf-8"))
    payload = json.loads(result.stdout)
    assert record["manifest_schema_version"] == MANIFEST_SCHEMA_VERSION == 3
    assert record["pack_version"] == "1.0.0"
    assert record["split"] == "dev"
    assert record["holdout_digest_verified"] is False
    assert record["subset_rule"] == SUBSET_RULE
    assert "--dev-pack" not in record["command"]
    assert payload["pack_id"] == record["pack_id"]
    assert payload["version"] == record["pack_version"]
    assert payload["split"] == record["split"]


def test_a_dev_run_records_an_explicit_dev_pack(tmp_path) -> None:
    """A recorded command must not drop a flag the caller actually passed."""

    manifest = tmp_path / "manifest.json"
    other = tmp_path / "other_dev.json"
    shutil.copyfile(PACK, other)

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(PACK),
            "--dev-pack",
            str(other),
            "--manifest",
            str(manifest),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    record = json.loads(manifest.read_text(encoding="utf-8"))
    assert record["split"] == "dev"
    assert f"--dev-pack {other}" in record["command"]


def test_holdout_manifest_records_the_verified_digest(tmp_path) -> None:
    dev, holdout = _copy_pair(tmp_path)
    manifest = tmp_path / "manifest.json"

    result = runner.invoke(
        app,
        [
            "eval",
            "beliefbench",
            "--pack",
            str(holdout),
            "--allow-holdout",
            "--dev-pack",
            str(dev),
            "--manifest",
            str(manifest),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    record = json.loads(manifest.read_text(encoding="utf-8"))
    assert record["split"] == "holdout"
    assert record["holdout_digest_verified"] is True
    assert record["subset_rule"] == HOLDOUT_SUBSET_RULE
    assert "--dev-pack" in record["command"]
    assert record["pack_sha256"] == pack_sha256(holdout)


def test_a_dev_run_never_reads_the_holdout(tmp_path) -> None:
    """A corrupted holdout cannot move a dev manifest or a dev score."""

    dev, holdout = _copy_pair(tmp_path)
    manifest = tmp_path / "manifest.json"
    command = [
        "eval",
        "beliefbench",
        "--pack",
        str(dev),
        "--manifest",
        str(manifest),
        "--json",
    ]

    first = runner.invoke(app, command)
    assert first.exit_code == 0, first.output
    first_manifest = manifest.read_bytes()
    first_payload = json.loads(first.stdout)

    holdout.write_text(holdout.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    second = runner.invoke(app, command)
    assert second.exit_code == 0, second.output
    assert manifest.read_bytes() == first_manifest
    assert json.loads(second.stdout) == first_payload


def test_a_holdout_run_ignores_a_changed_dev_pack(tmp_path) -> None:
    """The dev pack is read only to prove no overlap; it cannot move a score."""

    dev, holdout = _copy_pair(tmp_path)
    manifest = tmp_path / "manifest.json"
    command = [
        "eval",
        "beliefbench",
        "--pack",
        str(holdout),
        "--allow-holdout",
        "--dev-pack",
        str(dev),
        "--manifest",
        str(manifest),
        "--json",
    ]

    first = runner.invoke(app, command)
    assert first.exit_code == 0, first.output
    first_manifest = manifest.read_bytes()
    first_payload = json.loads(first.stdout)

    payload = _payload(dev)
    payload["provenance"]["note"] = payload["provenance"]["note"] + " (re-authored)"
    dev.write_text(json.dumps(payload), encoding="utf-8")

    second = runner.invoke(app, command)
    assert second.exit_code == 0, second.output
    assert manifest.read_bytes() == first_manifest
    assert json.loads(second.stdout)["baselines"] == first_payload["baselines"]


def test_two_holdout_runs_are_byte_identical(tmp_path) -> None:
    dev, holdout = _copy_pair(tmp_path)
    manifest = tmp_path / "manifest.json"
    command = [
        "eval",
        "beliefbench",
        "--pack",
        str(holdout),
        "--allow-holdout",
        "--dev-pack",
        str(dev),
        "--manifest",
        str(manifest),
        "--json",
    ]

    first = runner.invoke(app, command)
    assert first.exit_code == 0, first.output
    first_bytes = manifest.read_bytes()
    first_stdout = first.stdout

    second = runner.invoke(app, command)
    assert second.exit_code == 0, second.output
    assert second.stdout == first_stdout
    assert manifest.read_bytes() == first_bytes


def test_manifest_helper_records_the_split_without_a_cli(tmp_path) -> None:
    bench = load_pack(HOLDOUT, allow_holdout=True)
    manifest = build_manifest(
        HOLDOUT,
        bench,
        command="janus eval beliefbench --pack holdout --allow-holdout",
        holdout_digest_verified=True,
    )

    assert manifest["pack_version"] == "1.0.0"
    assert manifest["split"] == "holdout"
    assert manifest["holdout_digest_verified"] is True


# Docs -----------------------------------------------------------------------


def test_docs_state_the_holdout_policy() -> None:
    text = (ROOT / "docs" / "BELIEFBENCH.md").read_text(encoding="utf-8")

    assert text.count("holdout") >= 3
    assert "may not be used for tuning" in text
    assert "## Dev and holdout splits" in text
    assert "## Adding a live pack" in text


def test_eval_docs_list_the_fifth_condition() -> None:
    text = (ROOT / "docs" / "EVAL.md").read_text(encoding="utf-8")

    assert HOLDOUT_OVERLAP in text
