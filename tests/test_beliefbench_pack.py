from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.baselines import run_baselines
from janus.eval.beliefbench import (
    PACK_MIN_SCENARIOS,
    PACK_MIN_SCENARIOS_PER_HORIZON,
    PACK_MIN_SCENARIOS_PER_TAG,
    REGIMES,
    BeliefBenchPackError,
    ScenarioResult,
    load_pack,
    pack_coverage,
)

PACK = Path("core/janus/eval/packs/beliefbench_core.json")

HORIZONS = ["1D", "1W", "1M", "3M", "1Y"]
TAGS = ["tech", "energy", "healthcare", "consumer", "industrials", "financials"]


def _payload(n: int = 100) -> dict:
    """A pack that satisfies the rule, built here rather than read from the file."""

    scenarios = []
    for index in range(n):
        as_of = datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=10 * index)
        scenarios.append(
            {
                "id": f"case-{index:03d}",
                "entity_id": f"ENT{index % 7}",
                "as_of": as_of.isoformat(),
                "resolved_at": (as_of + timedelta(days=30)).isoformat(),
                "question": f"Will ENT{index % 7} beat case {index}?",
                "resolution": {"outcome": 1.0},
                "horizon": HORIZONS[index % 5],
                "tags": [TAGS[index % 6]],
                "regime": REGIMES[index % 3],
            }
        )
    return {
        "pack_id": "fixture-pack",
        "version": "1.0.0",
        "provenance": {"authored": "in-repo"},
        "scenarios": scenarios,
    }


def _write(tmp_path, payload: dict) -> Path:
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(payload))
    return path


def test_core_pack_satisfies_the_coverage_rule_from_the_file() -> None:
    payload = json.loads(PACK.read_text())
    bench = load_pack(PACK)
    coverage = pack_coverage(bench)

    # Every number is computed from the committed file, not from a test tally.
    assert coverage["scenarios"] == len(payload["scenarios"])
    assert coverage["scenarios"] >= PACK_MIN_SCENARIOS
    assert len(coverage["horizons"]) >= 5
    assert min(coverage["horizons"].values()) >= PACK_MIN_SCENARIOS_PER_HORIZON
    assert len(coverage["tags"]) >= 6
    assert min(coverage["tags"].values()) >= PACK_MIN_SCENARIOS_PER_TAG
    assert set(coverage["regimes"]) == set(REGIMES)
    assert all(scenario["regime"] in REGIMES for scenario in payload["scenarios"])
    assert bench.pack_id == payload["pack_id"]
    assert bench.provenance["authored"] == "in-repo"


def test_pack_with_99_scenarios_is_refused_naming_the_bucket(tmp_path) -> None:
    path = _write(tmp_path, _payload(99))

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    message = str(error.value)
    assert "99 scenarios" in message
    assert f"needs at least {PACK_MIN_SCENARIOS}" in message


def test_pack_with_a_thin_horizon_is_refused_naming_the_horizon(tmp_path) -> None:
    payload = _payload()
    moved = 0
    for scenario in payload["scenarios"]:
        if scenario["horizon"] == "1D" and moved < 11:
            scenario["horizon"] = "3M"
            moved += 1
    path = _write(tmp_path, payload)

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    message = str(error.value)
    assert "horizon 1D" in message
    assert f"needs at least {PACK_MIN_SCENARIOS_PER_HORIZON}" in message


def test_pack_with_a_thin_tag_is_refused_naming_the_tag(tmp_path) -> None:
    payload = _payload()
    moved = 0
    for scenario in payload["scenarios"]:
        if scenario["tags"] == ["tech"] and moved < 12:
            scenario["tags"] = ["energy"]
            moved += 1
    path = _write(tmp_path, payload)

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    message = str(error.value)
    assert "tag tech" in message
    assert f"needs at least {PACK_MIN_SCENARIOS_PER_TAG}" in message


def test_scenario_without_a_regime_is_refused_by_id(tmp_path) -> None:
    payload = _payload()
    payload["scenarios"][3].pop("regime")
    path = _write(tmp_path, payload)

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    assert "case-003" in str(error.value)
    assert "regime" in str(error.value)


def test_pack_refuses_third_party_provenance(tmp_path) -> None:
    payload = _payload()
    payload["provenance"]["authored"] = "third-party"
    path = _write(tmp_path, payload)

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    assert "in-repo" in str(error.value)


def test_near_duplicate_names_both_ids(tmp_path) -> None:
    payload = _payload()
    original = payload["scenarios"][0]
    duplicate = dict(original)
    duplicate["id"] = "case-dup"
    # Same entity, as_of and question modulo whitespace and case: the rule the
    # pack itself cannot lean on `add`'s id check to hide.
    duplicate["question"] = "  " + original["question"].upper() + "  "
    payload["scenarios"].append(duplicate)
    path = _write(tmp_path, payload)

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    message = str(error.value)
    assert "case-000" in message
    assert "case-dup" in message


def test_baselines_over_the_pack_are_deterministic() -> None:
    bench = load_pack(PACK)

    first = run_baselines(bench)
    second = run_baselines(bench)

    assert set(first) == {"always_up", "always_down", "random"}
    for name in first:
        assert first[name] == second[name], name
        assert first[name].n == len(bench)
        assert first[name].by_horizon == second[name].by_horizon
        assert first[name].by_tag == second[name].by_tag


def test_core_pack_carries_no_third_party_text() -> None:
    payload = json.loads(PACK.read_text())
    allowed = {
        "id",
        "entity_id",
        "as_of",
        "resolved_at",
        "question",
        "resolution",
        "horizon",
        "tags",
        "regime",
    }

    assert payload["provenance"]["authored"] == "in-repo"
    assert "no third-party" in payload["provenance"]["note"]
    for scenario in payload["scenarios"]:
        assert set(scenario) == allowed
        assert scenario["resolution"].keys() == {"outcome"}
        # Entities are ours; a real benchmark's entity list would arrive with a
        # source field, which the pack does not carry.
        assert scenario["entity_id"].isupper()


def test_cli_runs_the_pack_and_reports_coverage(tmp_path) -> None:
    manifest = tmp_path / "manifest.json"
    result = CliRunner().invoke(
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
    payload = json.loads(result.output)
    committed = json.loads(PACK.read_text())["scenarios"]
    assert payload["pack_id"] == "beliefbench-core-v1"
    assert payload["scenarios"] == len(committed)
    assert payload["contamination"] == []
    assert payload["manifest"] == str(manifest)
    assert manifest.exists()
    assert payload["coverage"]["horizons"] == {
        horizon: sum(1 for case in committed if case["horizon"] == horizon)
        for horizon in {case["horizon"] for case in committed}
    }
    assert set(payload["baselines"]) == {"always_up", "always_down", "random"}
    assert payload["baselines"]["always_up"]["n"] == payload["scenarios"]


def test_cli_refuses_a_broken_pack_with_rc_1(tmp_path) -> None:
    path = _write(tmp_path, _payload(99))

    result = CliRunner().invoke(
        app, ["eval", "beliefbench", "--pack", str(path), "--json"]
    )

    assert result.exit_code == 1
    assert "needs at least 100" in result.output


def test_repeated_tag_in_one_scenario_does_not_satisfy_the_tag_rule(tmp_path) -> None:
    payload = _payload(120)
    # Move every real "tech" scenario out, then pad the rule with repeats.
    # Eight slots from two scenarios is not eight scenarios.
    for scenario in payload["scenarios"]:
        if scenario["tags"] == ["tech"]:
            scenario["tags"] = ["energy"]
    for scenario in payload["scenarios"][:2]:
        scenario["tags"] = ["tech"] * 4
    path = _write(tmp_path, payload)

    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(path)

    message = str(error.value)
    assert "tag tech" in message
    assert f"needs at least {PACK_MIN_SCENARIOS_PER_TAG}" in message


def test_by_tag_counts_a_repeated_tag_scenario_once(tmp_path) -> None:
    payload = _payload(120)
    payload["scenarios"][0]["tags"] = ["tech", "tech"]
    path = _write(tmp_path, payload)

    bench = load_pack(path)
    report = bench.run(lambda scenario: ScenarioResult(scenario.id, 0.5, 1.0))

    assert report.n == 120
    assert report.by_tag["tech"]["n"] == 20.0
