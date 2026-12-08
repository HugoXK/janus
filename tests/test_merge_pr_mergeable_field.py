"""#761: ``require_mergeable()`` reads a field ``gh pr view`` actually has.

`gh pr view "$PR" --json mergeable,mergeableState` is rejected by `gh` — the
real field is `mergeStateStatus`, and `mergeableState` is a *REST* payload key
that `--json` never accepts. The failed read left `stdout` empty, the
here-string still supplied a newline, `read` returned 0 with two empty fields,
and the `case` fell through to its refusal arm: every merge on `5a8c05b` died
before `gh pr merge`, with the empty-read tell `mergeable=unknown`.

The states `gh` returns are upper case (`CLEAN`, `UNSTABLE`, `BLOCKED`,
`DIRTY`, `UNKNOWN`) while the `case` arms speak lower case, so the rename alone
would have made the `clean` arm unreachable too.

These tests drive the real script through the ``merge_pr_fixture`` fake ``gh``:
no network, no branch, no real merge. They pin

* the invocation shape — the field name and the lowercasing, both inside the
  single read, and no `mergeableState` anywhere in the argv;
* the refusals the card names — `DIRTY`, `BLOCKED`, `UNKNOWN` — each naming the
  state and calling no `pr merge` (the states are what the real `-q` emits after
  its downcase; the fake `gh` returns the seeded line verbatim);
* the mirror cases — a lower-case `clean` still merges, and `--dry-run` still
  exits 0 without a merge;
* an empty read as a *named* read failure, not as `mergeable=unknown`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import merge_pr_fixture


def _mergeable(tmp_path: Path, state: str) -> dict[str, str]:
    """Seed the fake ``gh`` with the shape the merge endpoint returns."""

    path = tmp_path / "mergeable.txt"
    path.write_text(f"MERGEABLE\t{state}\n", encoding="utf-8")
    return {"GH_MERGEABLE_FILE": str(path)}


def _merge_calls(log_text: str) -> list[str]:
    return [line for line in log_text.splitlines() if line.startswith("pr merge")]


def _mergeable_reads(log_text: str) -> list[str]:
    return [
        line
        for line in log_text.splitlines()
        if line.startswith("pr view") and "--json mergeable" in line
    ]


def test_the_read_asks_for_a_real_field_and_lowercases_inside_it(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env=_mergeable(tmp_path, "clean")
    )

    assert result.returncode == 0, result.stderr
    reads = _mergeable_reads(log)
    assert reads, log
    for read in reads:
        assert "--json mergeable,mergeStateStatus" in read
        # AC1: the downcase is part of the logged read, not a second path.
        assert "ascii_downcase" in read
        assert "mergeableState" not in read
    assert "mergeableState" not in log


@pytest.mark.parametrize("state", ("dirty", "blocked", "unknown"))
def test_a_non_clean_state_refuses_naming_it_and_never_merges(
    tmp_path, state: str
) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env=_mergeable(tmp_path, state)
    )

    assert result.returncode != 0
    assert f"mergeable_state={state}" in result.stderr, result.stderr
    assert _merge_calls(log) == []
    assert "would run:" not in result.stdout


def test_an_empty_read_is_a_named_refusal_not_an_unknown_state(tmp_path) -> None:
    """The empty-read hole: `read` succeeds on an empty here-string."""

    path = tmp_path / "mergeable.txt"
    path.write_text("\n", encoding="utf-8")

    result, log = merge_pr_fixture.run(
        tmp_path, extra_env={"GH_MERGEABLE_FILE": str(path)}
    )

    assert result.returncode != 0
    assert "cannot read the merge endpoint's verdict" in result.stderr, result.stderr
    assert "mergeable=unknown" not in result.stderr
    assert _merge_calls(log) == []


def test_the_dry_run_exits_zero_against_a_clean_pr(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env={"MERGE_PR_DRY_RUN": "1"}
    )

    assert result.returncode == 0, result.stderr
    assert "would run:" in result.stdout
    assert _merge_calls(log) == []
