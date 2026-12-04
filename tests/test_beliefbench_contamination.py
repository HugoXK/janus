"""The four contamination conditions and the reproducibility manifest.

Each condition has a failing and a passing fixture under
``tests/fixtures/beliefbench_contamination``. The fixtures are deliberately
small: ``load_pack(..., enforce_coverage=False)`` skips the 100-scenario coverage
rule so a test can isolate one condition, but it never skips contamination.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.eval.beliefbench import (
    ANSWER_IN_EVIDENCE,
    ANSWER_IN_QUESTION,
    CONTAMINATION_CONDITIONS,
    HOLDOUT_OVERLAP,
    OVERLAPPING_CONFLICT,
    POST_AS_OF_IMPORT,
    SUBSET_RULE,
    BeliefBench,
    BeliefBenchPackError,
    ContaminationHit,
    Evidence,
    Scenario,
    build_manifest,
    contamination_report,
    load_pack,
    pack_coverage,
    pack_sha256,
    write_manifest,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "beliefbench_contamination"
PACK = ROOT / "core" / "janus" / "eval" / "packs" / "beliefbench_core.json"
runner = CliRunner()


def _bench(stem: str) -> BeliefBench:
    """Build the bench without load_pack's contamination refusal."""

    payload = json.loads((FIXTURES / f"{stem}.json").read_text(encoding="utf-8"))
    bench = BeliefBench(pack_id=payload["pack_id"])
    for item in payload["scenarios"]:
        bench.add(Scenario.from_dict(item))
    return bench


def _triples(bench: BeliefBench) -> list[tuple[str, str, str]]:
    return [
        (hit.scenario_id, hit.condition, hit.field)
        for hit in contamination_report(bench)
    ]


FAILING = {
    "answer-in-evidence": [
        ("bb-contam-evidence", ANSWER_IN_EVIDENCE, "evidence[0]"),
    ],
    "answer-in-question": [
        ("bb-contam-question", ANSWER_IN_QUESTION, "question"),
    ],
    "overlapping-conflict": [
        (
            "bb-contam-window-a",
            OVERLAPPING_CONFLICT,
            "resolution_window:bb-contam-window-b",
        ),
        (
            "bb-contam-window-b",
            OVERLAPPING_CONFLICT,
            "resolution_window:bb-contam-window-a",
        ),
    ],
    "post-as-of-import": [
        ("bb-contam-import", POST_AS_OF_IMPORT, "evidence[0].observed_at"),
    ],
    "numeric-unequal-answer": [
        (
            "bb-num-window-a",
            OVERLAPPING_CONFLICT,
            "resolution_window:bb-num-window-b",
        ),
        (
            "bb-num-window-b",
            OVERLAPPING_CONFLICT,
            "resolution_window:bb-num-window-a",
        ),
    ],
}


@pytest.mark.parametrize("stem,expected", sorted(FAILING.items()))
def test_failing_fixture_reports_the_exact_triples(stem, expected) -> None:
    assert _triples(_bench(f"{stem}-fail")) == expected


@pytest.mark.parametrize("stem", sorted(FAILING))
def test_passing_fixture_reports_nothing(stem) -> None:
    assert _triples(_bench(f"{stem}-pass")) == []


@pytest.mark.parametrize("stem", sorted(FAILING))
def test_load_pack_refuses_a_contaminated_fixture(stem) -> None:
    with pytest.raises(BeliefBenchPackError) as error:
        load_pack(FIXTURES / f"{stem}-fail.json", enforce_coverage=False)

    message = str(error.value)
    assert "contaminated" in message
    for scenario_id, condition, field in FAILING[stem]:
        assert scenario_id in message
        assert condition in message
        assert field in message


def test_report_is_independent_of_scenario_order() -> None:
    forward = _bench("overlapping-conflict-fail")
    backward = BeliefBench(pack_id=forward.pack_id)
    for scenario in reversed(forward.scenarios):
        backward.add(scenario)

    assert contamination_report(forward) == contamination_report(backward)


def test_numeric_answer_in_question_uses_number_tokens_not_substrings() -> None:
    def scenario(question: str) -> Scenario:
        return Scenario(
            id="bb-numeric",
            entity_id="ACME",
            as_of=datetime(2024, 1, 1, tzinfo=timezone.utc),
            resolved_at=datetime(2024, 2, 1, tzinfo=timezone.utc),
            question=question,
            resolution={"outcome": 1, "answer": 120.5},
        )

    hit = contamination_report(BeliefBench(scenarios=[scenario(
        "Will Acme report revenue above 120.50?"
    )]))
    clean = contamination_report(BeliefBench(scenarios=[scenario(
        "Will Acme report revenue above 1200?"
    )]))

    assert hit == [
        ContaminationHit("bb-numeric", ANSWER_IN_QUESTION, "question")
    ]
    assert clean == []


def test_non_overlapping_windows_cannot_conflict() -> None:
    def scenario(identifier: str, as_of: str, resolved_at: str, outcome: int) -> Scenario:
        return Scenario(
            id=identifier,
            entity_id="ACME",
            as_of=datetime.fromisoformat(as_of),
            resolved_at=datetime.fromisoformat(resolved_at),
            question=f"Will Acme revenue exceed {identifier}?",
            resolution={"outcome": outcome},
            metric="revenue",
        )

    bench = BeliefBench(
        scenarios=[
            scenario(
                "bb-first",
                "2024-01-01T00:00:00+00:00",
                "2024-02-01T00:00:00+00:00",
                1,
            ),
            scenario(
                "bb-second",
                "2024-02-01T00:00:00+00:00",
                "2024-03-01T00:00:00+00:00",
                0,
            ),
        ]
    )

    assert contamination_report(bench) == []


def test_committed_pack_is_clean_and_still_covers_the_rule() -> None:
    bench = load_pack(PACK)

    assert contamination_report(bench) == []
    assert pack_coverage(bench)["scenarios"] >= 100


def test_evidence_and_metric_round_trip() -> None:
    scenario = Scenario(
        id="bb-round-trip",
        entity_id="ACME",
        as_of=datetime(2024, 1, 1, tzinfo=timezone.utc),
        resolved_at=datetime(2024, 2, 1, tzinfo=timezone.utc),
        question="Will Acme report revenue above plan?",
        resolution={"outcome": 1, "answer": "120.5"},
        evidence=(
            Evidence(
                text="A filing.",
                observed_at=datetime(2023, 12, 1, tzinfo=timezone.utc),
            ),
        ),
        metric="revenue",
    )

    assert Scenario.from_dict(scenario.to_dict()) == scenario
    assert "evidence" in scenario.to_dict()
    assert "metric" in scenario.to_dict()


def test_empty_evidence_and_metric_are_not_serialized() -> None:
    scenario = Scenario(
        id="bb-plain",
        entity_id="ACME",
        as_of=datetime(2024, 1, 1, tzinfo=timezone.utc),
        resolved_at=datetime(2024, 2, 1, tzinfo=timezone.utc),
        question="Will Acme report revenue above plan?",
        resolution={"outcome": 1},
    )

    payload = scenario.to_dict()
    assert "evidence" not in payload
    assert "metric" not in payload


# The manifest ---------------------------------------------------------------


def _manifest_command(pack: Path, manifest: Path) -> str:
    return f"janus eval beliefbench --pack {pack} --manifest {manifest}"


def test_manifest_names_the_pack_harness_and_subset(tmp_path) -> None:
    bench = load_pack(PACK)
    manifest = build_manifest(
        PACK, bench, command=_manifest_command(PACK, tmp_path / "m.json")
    )

    assert manifest["manifest_schema_version"] == 3
    assert manifest["pack_id"] == "beliefbench-core-v1"
    assert manifest["pack_version"] == "1.0.0"
    assert manifest["split"] == "dev"
    assert manifest["holdout_digest_verified"] is False
    assert manifest["pack_sha256"] == hashlib.sha256(PACK.read_bytes()).hexdigest()
    assert manifest["scenario_count"] == len(bench)
    assert manifest["scenario_ids"] == sorted(scenario.id for scenario in bench.scenarios)
    assert manifest["subset_rule"] == SUBSET_RULE
    assert manifest["harness"]["cli_version"]
    for key in ("beliefbench_sha256", "baselines_sha256"):
        digest = manifest["harness"][key]
        assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    assert manifest["command"].startswith("janus eval beliefbench --pack")


def test_two_runs_write_byte_identical_manifests(tmp_path) -> None:
    manifest = tmp_path / "manifest.json"
    command = [
        "eval",
        "beliefbench",
        "--pack",
        str(PACK),
        "--manifest",
        str(manifest),
        "--json",
    ]

    first = runner.invoke(app, command)
    assert first.exit_code == 0, first.output
    first_bytes = manifest.read_bytes()
    first_payload = json.loads(first.stdout)

    second = runner.invoke(app, command)
    assert second.exit_code == 0, second.output

    assert manifest.read_bytes() == first_bytes
    assert json.loads(second.stdout)["pack_id"] == first_payload["pack_id"]
    assert first_payload["contamination"] == []


def test_one_changed_pack_byte_changes_the_pack_hash(tmp_path) -> None:
    copy = tmp_path / "pack.json"
    shutil.copyfile(PACK, copy)
    before = pack_sha256(copy)
    original = copy.read_text(encoding="utf-8")
    copy.write_text(
        original.replace("no third-party benchmark text", "no third-party  benchmark text", 1),
        encoding="utf-8",
    )
    after = pack_sha256(copy)

    assert after != before


def test_rewriting_a_different_manifest_says_scores_are_not_comparable(tmp_path) -> None:
    pack = tmp_path / "pack.json"
    shutil.copyfile(PACK, pack)
    manifest = tmp_path / "manifest.json"
    command = [
        "eval",
        "beliefbench",
        "--pack",
        str(pack),
        "--manifest",
        str(manifest),
        "--json",
    ]

    assert runner.invoke(app, command).exit_code == 0
    original = pack.read_text(encoding="utf-8")
    pack.write_text(
        original.replace("no third-party benchmark text", "no third-party  benchmark text", 1),
        encoding="utf-8",
    )
    result = runner.invoke(app, command)

    assert result.exit_code == 0, result.output
    assert "not comparable" in result.stderr
    assert json.loads(result.stdout)["contamination"] == []


def test_write_manifest_reports_whether_the_previous_record_differed(tmp_path) -> None:
    path = tmp_path / "manifest.json"
    first = {"pack_sha256": "a"}
    second = {"pack_sha256": "b"}

    assert write_manifest(path, first) is False
    assert write_manifest(path, first) is False
    assert write_manifest(path, second) is True


def test_json_without_a_manifest_is_refused() -> None:
    result = runner.invoke(
        app, ["eval", "beliefbench", "--pack", str(PACK), "--json"]
    )

    # #322 AC3: a missing required option is a *usage* error, so rc 2, not the
    # rc 1 the data paths use.
    assert result.exit_code == 2
    assert "--manifest" in result.stderr
    assert "reproducible" in result.stderr


def test_docs_state_the_conditions_in_the_same_words() -> None:
    text = (ROOT / "docs" / "EVAL.md").read_text(encoding="utf-8")

    assert CONTAMINATION_CONDITIONS == (
        ANSWER_IN_EVIDENCE,
        ANSWER_IN_QUESTION,
        OVERLAPPING_CONFLICT,
        POST_AS_OF_IMPORT,
        HOLDOUT_OVERLAP,
    )
    for condition in CONTAMINATION_CONDITIONS:
        assert condition in text, condition
    assert "pack_sha256" in text
    assert "--manifest" in text


NUM_AS_OF = datetime(2026, 2, 1, tzinfo=timezone.utc)
NUM_RESOLVED = datetime(2026, 3, 1, tzinfo=timezone.utc)


def _num_scenario(
    identifier: str, resolution: dict, *, evidence: tuple[str, ...] = ()
) -> Scenario:
    return Scenario(
        id=identifier,
        entity_id="ACME",
        as_of=NUM_AS_OF,
        resolved_at=NUM_RESOLVED,
        question="Will Acme beat the index?",
        resolution=resolution,
        metric="return",
        evidence=tuple(Evidence(text=text) for text in evidence),
    )


def _num_hits(*scenarios: Scenario) -> list[tuple[str, str, str]]:
    return _triples(BeliefBench(pack_id="numeric", scenarios=list(scenarios)))


def test_equivalent_numeric_answers_do_not_conflict() -> None:
    """#309 AC1: ``0.5`` and ``0.50`` are the same answer, not a conflict."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1, "answer": "0.5"}),
        _num_scenario("s2", {"outcome": 1, "answer": "0.50"}),
    ) == []


def test_different_numeric_answers_still_conflict() -> None:
    """#309 AC2: decimal normalization does not swallow a real conflict."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1, "answer": "0.5"}),
        _num_scenario("s2", {"outcome": 1, "answer": "0.51"}),
    ) == [
        ("s1", OVERLAPPING_CONFLICT, "resolution_window:s2"),
        ("s2", OVERLAPPING_CONFLICT, "resolution_window:s1"),
    ]


def test_numeric_and_text_signatures_do_not_cross_compare() -> None:
    """#309 AC3: a number and a word are never the same answer."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1, "answer": "0.5"}),
        _num_scenario("s2", {"outcome": 1, "answer": "half"}),
    ) == [
        ("s1", OVERLAPPING_CONFLICT, "resolution_window:s2"),
        ("s2", OVERLAPPING_CONFLICT, "resolution_window:s1"),
    ]


def test_binary_answer_word_is_not_split_from_the_outcome() -> None:
    """A stated ``answer="up"`` and an outcome-only ``1`` are one answer."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1, "answer": "up"}),
        _num_scenario("s2", {"outcome": 1}),
    ) == []


def test_numeric_answer_conflicts_with_the_outcome_word() -> None:
    """#309 AC3: ``answer=1`` stays a number next to the outcome word "up"."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1, "answer": 1}),
        _num_scenario("s2", {"outcome": 1}),
    ) == [
        ("s1", OVERLAPPING_CONFLICT, "resolution_window:s2"),
        ("s2", OVERLAPPING_CONFLICT, "resolution_window:s1"),
    ]


def test_numeric_answer_in_evidence_matches_token_not_substring() -> None:
    """#309 AC4: 42 is in "printed 42", not in "12.42"."""

    hit = _num_hits(
        _num_scenario(
            "s1",
            {"outcome": 1, "answer": 42},
            evidence=("The release printed 42 on the tape.",),
        )
    )
    miss = _num_hits(
        _num_scenario(
            "s1",
            {"outcome": 1, "answer": 42},
            evidence=("The release printed 12.42 on the tape.",),
        )
    )

    assert hit == [("s1", ANSWER_IN_EVIDENCE, "evidence[0]")]
    assert miss == []


def test_boolean_answer_is_not_a_number() -> None:
    """#309 AC5: ``true`` neither matches nor conflicts as a number."""

    assert _num_hits(
        _num_scenario(
            "s1", {"outcome": 1, "answer": True}, evidence=("The release printed 1.",)
        )
    ) == []


def test_number_equality_is_exact() -> None:
    """#309 AC6: exact decimal equality, no float tolerance."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1, "answer": 120.5}),
        _num_scenario("s2", {"outcome": 1, "answer": 120.5000001}),
    ) == [
        ("s1", OVERLAPPING_CONFLICT, "resolution_window:s2"),
        ("s2", OVERLAPPING_CONFLICT, "resolution_window:s1"),
    ]


def test_outcome_only_scenario_is_unchanged() -> None:
    """#309 AC7: a bare outcome still never matches the word "update"."""

    assert _num_hits(
        _num_scenario("s1", {"outcome": 1}, evidence=("The update shipped.",))
    ) == []


def test_numeric_equal_answer_fixture_reports_nothing() -> None:
    """The committed pass fixture loads clean through the fixture harness."""

    assert _triples(_bench("numeric-equal-answer-pass")) == []
