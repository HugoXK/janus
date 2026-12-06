"""Slice 2 of #557, AC10: one head's check runs are read by attempt, not by name.

GitHub keeps every attempt of a required context at the same head. The gate used
to take "any success", so an old green attempt could outvote a newer red one,
and a re-run started from the wrong run left both conclusions listed (`#498`:
`47515677880` / `47515677845` at 11:40, re-run as `47520391285` / `47520391374`
at 12:34, the older pair green by 12:37). The three cases below pin the choice by
the newest attempt at this head, and refuse a run that belongs to another head.

These drive the real ``scripts/merge-pr.sh`` through the fake ``gh``: no network,
no branch, no real merge.
"""

from __future__ import annotations

from tests import merge_pr_fixture

HEAD = merge_pr_fixture.HEAD
OTHER = merge_pr_fixture.OTHER_HEAD


def _run(
    name: str, conclusion: str, stamp: str, *, head: str = HEAD
) -> dict[str, object]:
    return merge_pr_fixture.check_run(name, conclusion, stamp, head=head)


def _merges(log_text: str) -> list[str]:
    return [line for line in log_text.splitlines() if line.startswith("pr merge")]


def test_an_older_failure_does_not_refuse_a_later_success(tmp_path) -> None:
    runs = [
        _run("review-gate", "failure", "2026-11-30T01:00:00Z"),
        _run("review-gate", "success", "2026-11-30T02:00:00Z"),
        _run("merge-gate", "success", "2026-11-30T02:00:00Z"),
        _run("tests-ok", "success", "2026-11-30T02:00:00Z"),
    ]

    result, log = merge_pr_fixture.run(tmp_path, check_runs=runs)

    assert result.returncode == 0, result.stderr
    assert len(_merges(log)) == 1


def test_an_older_success_does_not_outvote_a_later_failure(tmp_path) -> None:
    runs = [
        _run("review-gate", "success", "2026-11-30T01:00:00Z"),
        _run("review-gate", "failure", "2026-11-30T02:00:00Z"),
        _run("merge-gate", "success", "2026-11-30T02:00:00Z"),
        _run("tests-ok", "success", "2026-11-30T02:00:00Z"),
    ]

    result, log = merge_pr_fixture.run(tmp_path, check_runs=runs)

    assert result.returncode != 0
    assert "review-gate" in result.stdout, result.stdout
    assert _merges(log) == []


def test_a_green_run_at_another_head_does_not_count(tmp_path) -> None:
    runs = [
        _run("tests-ok", "success", "2026-11-30T02:00:00Z", head=OTHER),
        _run("review-gate", "success", "2026-11-30T02:00:00Z", head=OTHER),
        _run("merge-gate", "success", "2026-11-30T02:00:00Z", head=OTHER),
    ]

    result, log = merge_pr_fixture.run(tmp_path, check_runs=runs)

    assert result.returncode != 0
    assert "another head does not count" in result.stdout, result.stdout
    assert OTHER[:12] in result.stdout, result.stdout
    assert _merges(log) == []
