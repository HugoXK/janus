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


# --- #667: timestamps are second-granular, so a re-run ties the row it replaces.
TIE = "2026-12-07T06:00:00Z"


def _tie_run(
    run_id: int, conclusion: str, name: str = "tests-ok", stamp: str = TIE
) -> dict:
    """A run that differs from its twin only in id and conclusion (AC1 shape)."""

    return {
        "id": run_id,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": stamp,
        "html_url": f"https://x/{run_id}",
    }


def _green_rest() -> list[dict]:
    return [
        _run("merge-gate", "success", "2026-12-07T05:00:00Z"),
        _run("review-gate", "success", "2026-12-07T05:00:00Z"),
    ]


def test_tied_timestamps_resolve_by_id_not_by_payload_order() -> None:
    """AC1/AC2: the larger id is the later attempt, whatever order it arrives in."""

    red_newer = [_tie_run(11, "failure"), _tie_run(10, "success"), *_green_rest()]
    green_newer = [_tie_run(10, "failure"), _tie_run(11, "success"), *_green_rest()]

    first = evaluate(red_newer)
    second = evaluate(list(reversed(red_newer)))
    third = evaluate(green_newer)
    fourth = evaluate(list(reversed(green_newer)))

    # Same two rows, two payload orders, one verdict.
    assert first == second
    assert third == fourth
    # A red run that is the later attempt must still refuse the head.
    assert [name for name, _ in first[1]] == ["tests-ok"]
    assert first[0] == []
    # A green run that is the later attempt clears it, and the stale red stays a
    # named second attempt rather than a silent pass.
    assert third[0] == []
    assert third[1] == []


def test_three_tied_runs_pick_the_highest_id_in_any_order() -> None:
    """AC4: green-red-green in one second reads green; id, not position, decides."""

    runs = [
        _tie_run(12, "success"),
        _tie_run(11, "failure"),
        _tie_run(10, "success"),
        *_green_rest(),
    ]
    for order in (runs, list(reversed(runs)), [runs[1], runs[0], runs[2], *runs[3:]]):
        missing, failed = evaluate(order)
        assert missing == []
        assert failed == []


def test_the_cli_prints_both_tied_attempts_with_their_ids() -> None:
    """AC3: a tie must name each attempt's id, not one anonymous red row."""

    runs = [
        _tie_run(11, "failure"),
        _tie_run(10, "success"),
        *_green_rest(),
    ]
    script = Path(__file__).resolve().parents[1] / "scripts" / "merge_gate_status.py"

    def run_once() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), "abc1234"],
            input=json.dumps(runs),
            capture_output=True,
            text=True,
        )

    first = run_once()
    second = run_once()

    assert first.returncode == 1
    assert "id=11" in first.stdout
    assert "id=10" in first.stdout
    assert "re-run the failing run, not the green one" in first.stdout
    # AC5: the same input prints the same bytes twice.
    assert first.stdout == second.stdout
