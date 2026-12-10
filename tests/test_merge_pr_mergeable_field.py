"""The merge wrapper reads a field `gh` actually exposes (#761).

``gh pr view`` has no ``mergeableState`` field — that spelling comes from the
REST payload — and its real ``mergeStateStatus`` is an uppercase enum. The old
read therefore left ``stdout`` empty, ``read`` succeeded on the here-string's
newline, and every PR fell through to the ``*)`` refusal with
``mergeable=unknown``.

These tests drive the real script through the existing fake ``gh`` and pin the
corrected field, the in-read lowercasing, and the state arms that follow.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import merge_pr_fixture

ADVISORY = "sbom (CycloneDX, advisory)"


def _mergeable(tmp_path: Path, state: str) -> dict[str, str]:
    path = tmp_path / "mergeable.txt"
    path.write_text(f"true\t{state}\n", encoding="utf-8")
    return {"GH_MERGEABLE_FILE": str(path)}


def _field_read(log: str) -> str:
    reads = [
        line
        for line in log.splitlines()
        if line.startswith("pr view ") and "--json mergeable" in line
    ]
    assert len(reads) == 1, log
    return reads[0]


def _merges(log: str) -> list[str]:
    return [line for line in log.splitlines() if line.startswith("pr merge")]


def _failing(name: str, *, head: str = merge_pr_fixture.HEAD) -> list[dict]:
    return merge_pr_fixture.default_check_runs() + [
        merge_pr_fixture.check_run(name, "failure", "2026-11-30T04:00:00Z", head=head)
    ]


def test_the_read_names_the_real_field_and_lowercases_inside_the_query(
    tmp_path,
) -> None:
    result, log = merge_pr_fixture.run(tmp_path)

    assert result.returncode == 0, result.stderr
    read = _field_read(log)
    assert "--json mergeable,mergeStateStatus" in read
    assert "ascii_downcase" in read
    assert "mergeableState" not in log


@pytest.mark.parametrize("state", ["clean", "unknown", "dirty", "blocked", "behind"])
def test_clean_merges_and_every_other_state_refuses_by_name(
    tmp_path, state: str
) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env=_mergeable(tmp_path, state)
    )

    if state == "clean":
        assert result.returncode == 0, result.stderr
        assert len(_merges(log)) == 1
        return

    assert result.returncode != 0
    assert f"mergeable_state={state}" in result.stderr, result.stderr
    assert _merges(log) == []


def test_unknown_is_not_treated_as_clean(tmp_path) -> None:
    # ``unknown`` is what the real read yields for the uppercase ``UNKNOWN``
    # enum after ``ascii_downcase``; #743/#746 report it even with green checks.
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env=_mergeable(tmp_path, "unknown")
    )

    assert result.returncode != 0
    assert "mergeable_state=unknown" in result.stderr, result.stderr
    assert _merges(log) == []


def test_unstable_keeps_the_advisory_allowlist_behaviour(tmp_path) -> None:
    unlisted_dir = tmp_path / "unlisted"
    unlisted_dir.mkdir()
    unlisted, unlisted_log = merge_pr_fixture.run(
        unlisted_dir,
        check_runs=_failing("docs"),
        extra_env=_mergeable(unlisted_dir, "unstable"),
    )
    assert unlisted.returncode != 0
    assert "docs" in unlisted.stderr
    assert _merges(unlisted_log) == []

    listed_dir = tmp_path / "listed"
    listed_dir.mkdir()
    listed, listed_log = merge_pr_fixture.run(
        listed_dir,
        check_runs=_failing(ADVISORY),
        extra_env=_mergeable(listed_dir, "unstable"),
    )
    assert listed.returncode == 0, listed.stderr
    assert len(_merges(listed_log)) == 1
