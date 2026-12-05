from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts.merge_gate_status import duplicate_contexts, evaluate


def _run(name: str, conclusion: str, stamp: str) -> dict:
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": stamp,
    }


def test_latest_success_wins_over_an_older_failure() -> None:
    missing, failed = evaluate(
        [
            _run("review-gate", "failure", "2026-01-01T00:00:00Z"),
            _run("review-gate", "success", "2026-01-01T00:10:00Z"),
            _run("merge-gate", "success", "2026-01-01T00:10:00Z"),
            _run("tests-ok", "success", "2026-01-01T00:10:00Z"),
        ]
    )
    assert missing == []
    assert failed == []


def test_latest_failure_is_not_hidden_by_an_older_success() -> None:
    missing, failed = evaluate(
        [
            _run("review-gate", "success", "2026-01-01T00:00:00Z"),
            _run("review-gate", "failure", "2026-01-01T00:10:00Z"),
            _run("merge-gate", "success", "2026-01-01T00:10:00Z"),
            _run("tests-ok", "success", "2026-01-01T00:10:00Z"),
        ]
    )
    assert missing == []
    assert [name for name, _ in failed] == ["review-gate"]


def test_missing_required_check_fails() -> None:
    missing, failed = evaluate(
        [
            _run("tests-ok", "success", "2026-01-01T00:10:00Z"),
            _run("merge-gate", "success", "2026-01-01T00:10:00Z"),
        ]
    )
    assert missing == ["review-gate"]
    assert failed == []


def test_unrelated_checks_are_ignored() -> None:
    missing, failed = evaluate(
        [
            _run("lint", "failure", "2026-01-01T00:10:00Z"),
            _run("tests-ok", "success", "2026-01-01T00:10:00Z"),
            _run("review-gate", "success", "2026-01-01T00:10:00Z"),
            _run("merge-gate", "success", "2026-01-01T00:10:00Z"),
        ]
    )
    assert missing == []
    assert failed == []


def _run_at(name: str, conclusion: str, stamp: str, url: str) -> dict:
    return {**_run(name, conclusion, stamp), "html_url": url}


def test_one_context_with_two_conclusions_is_named() -> None:
    runs = [
        _run_at("review-gate", "success", "2026-12-05T03:00:00Z", "https://x/1"),
        _run_at("review-gate", "failure", "2026-12-05T04:00:00Z", "https://x/2"),
        _run("merge-gate", "success", "2026-12-05T04:00:00Z"),
        _run("tests-ok", "success", "2026-12-05T04:00:00Z"),
    ]

    assert duplicate_contexts(runs) == ["review-gate"]


def test_a_single_conclusion_is_not_a_duplicate() -> None:
    runs = [
        _run("review-gate", "failure", "2026-12-05T04:00:00Z"),
        _run("merge-gate", "success", "2026-12-05T04:00:00Z"),
        _run("tests-ok", "success", "2026-12-05T04:00:00Z"),
    ]

    assert duplicate_contexts(runs) == []


def test_the_cli_names_every_conclusion_and_the_failing_run() -> None:
    """`checks not green` sent operators to re-run the green attempt (#413)."""

    runs = [
        _run_at("review-gate", "success", "2026-12-05T03:00:00Z", "https://x/green"),
        _run_at("review-gate", "failure", "2026-12-05T04:00:00Z", "https://x/red"),
        _run("merge-gate", "success", "2026-12-05T04:00:00Z"),
        _run("tests-ok", "success", "2026-12-05T04:00:00Z"),
    ]
    script = Path(__file__).resolve().parents[1] / "scripts" / "merge_gate_status.py"
    result = subprocess.run(
        [sys.executable, str(script), "abc1234"],
        input=json.dumps(runs),
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "review-gate: 2 conclusions at this head" in result.stdout
    assert "success 2026-12-05T03:00:00Z https://x/green" in result.stdout
    assert "failure 2026-12-05T04:00:00Z https://x/red" in result.stdout
    assert "re-run the failing run, not the green one" in result.stdout
    # The old wording must be gone: it named no conclusion and no run.
    assert "checks not green" not in result.stdout
