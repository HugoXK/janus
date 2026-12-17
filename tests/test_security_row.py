"""A tiered merge must cite a Security row bound to its head (#395, #409).

`security_veto()` refuses only a live block, so a T2 PR with no row at all merged
through the sanctioned path (three of them on 2026-12-03). The row is the
production sentence, first line, full head, from a login in `SECURITY_LOGINS`;
markers and headers lift a veto but cannot name a head, so they never satisfy it.

`#409` makes the tier `max(declared label, floor(changed paths))`: a PR that
edits an enforcement path cannot declare itself T1, and a T2/T3 label replaced by
`risk:T1` after the newest review on the live head is refused unless a row
covers that head. The two guards are independent and each is tested with the
other guard's input absent.
"""

from __future__ import annotations

import sys
from pathlib import Path

from tests.test_merge_gate_veto import HEAD, _comment, merge_gate
from tests import merge_pr_fixture

ROOT = Path(__file__).resolve().parents[1]
OLD = "1111111111111111111111111111111111111111"
REVIEWED_AT = "2026-12-04T02:00:00Z"
RELABELLED_AT = "2026-12-04T03:00:00Z"


def _install(
    monkeypatch,
    *,
    labels=(),
    comments=(),
    reviews=None,
    timeline=(),
    files=(),
) -> None:
    def fake_api(path: str):
        if "/reviews" in path:
            if reviews is None:
                raise AssertionError("the row gate must not read reviews")
            return reviews
        if "/files" in path:
            return [row if isinstance(row, dict) else {"filename": row} for row in files]
        if path.startswith("/pulls/"):
            return {
                "user": {"login": "HugoXK"},
                "head": {"sha": HEAD},
                "labels": [{"name": name} for name in labels],
            }
        if "/timeline" in path:
            return list(timeline)
        if "/comments" in path:
            return list(comments)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)


def _run(monkeypatch, capsys, *args: str) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["merge_gate.py", *args])
    code = 0
    try:
        merge_gate.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _row_body(sha: str) -> str:
    """A substantive row: head, a read of the diff, and what was run (#876)."""

    return (
        f"Security: no blocker at {sha}\n\n"
        "Read the diff at this head: `.github/scripts/merge_gate.py` "
        "(`_security_rows`, `_row_covers`) and `tests/test_security_row.py`.\n\n"
        "Security-relevant properties: no new input parsing, no SQL/shell/path or "
        "URL construction, no secret material, and the head token is still matched "
        "exactly rather than by prefix.\n\n"
        "Ran: `uv run pytest tests/test_security_row.py` in this tree.\n"
    )


def _row(sha: str, login: str = "HugoXK", stamp: str = "2026-12-04T03:00:00Z") -> dict:
    comment = _comment(_row_body(sha), stamp, login)
    comment["id"] = 7001
    return comment


def test_row_bound_to_head_passes(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[_row(HEAD)])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert f"security row: comment 7001 at {HEAD}" in out


def test_a_bare_clearance_line_is_ignored_with_a_named_reason(monkeypatch, capsys) -> None:
    """#876: 65 bytes and a head token is not a security review."""

    ghost = _comment(f"Security: no blocker at {HEAD}", "2026-12-04T03:00:00Z")
    ghost["id"] = 7002
    _install(monkeypatch, labels=["risk:T2"], comments=[ghost])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: ignored" in out
    assert "comment 7002" in out
    assert "below the 400-byte floor" in out
    assert f"security row: comment 7002 at {HEAD}" not in out


def test_a_long_but_pathless_row_is_ignored(monkeypatch, capsys) -> None:
    """Length alone is not evidence: the row must name something it read."""

    padded = _comment(
        f"Security: no blocker at {HEAD}\n\n" + "Looks fine to me. " * 30,
        "2026-12-04T03:00:00Z",
    )
    padded["id"] = 7003
    _install(monkeypatch, labels=["risk:T2"], comments=[padded])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "comment 7003" in out
    assert "names no concrete path" in out


def test_a_newer_ghost_does_not_shadow_an_older_evidenced_row(monkeypatch, capsys) -> None:
    """Two rows for one head: the ghost is dropped, the evidenced row still counts."""

    ghost = _comment(f"Security: no blocker at {HEAD}", "2026-12-04T04:00:00Z")
    ghost["id"] = 7004
    _install(
        monkeypatch,
        labels=["risk:T2"],
        comments=[
            _at(HEAD, 7001, "2026-12-04T03:00:00Z"),
            ghost,
        ],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert f"security row: comment 7001 at {HEAD}" in out


def test_missing_row_blocks_merge(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out
    assert HEAD in out
    assert "Security: no blocker at <40-hex>" in out


def test_stale_row_blocks_merge(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T3"], comments=[_row(OLD)])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert OLD in out and HEAD in out


def _at(sha: str, comment_id: int, stamp: str) -> dict:
    """A row with a distinct comment id and `created_at`, for ranking tests."""

    return {
        "user": {"login": "HugoXK"},
        "body": _row_body(sha),
        "created_at": stamp,
        "id": comment_id,
    }


def test_a_newer_stale_row_does_not_shadow_a_covering_row(monkeypatch, capsys) -> None:
    """#699: clearance is coverage of the head, not being the newest row.

    `created_at` never moves on an edit, so a rebound row is always older than
    any row posted after it. Ranking by that stamp alone made rebinding
    invisible and let a later stale row veto a cleared head.
    """

    _install(
        monkeypatch,
        labels=["risk:T2"],
        comments=[
            _at(HEAD, 7101, "2026-12-04T02:00:00Z"),
            _at(OLD, 7102, "2026-12-04T03:00:00Z"),
        ],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert f"security row: comment 7101 at {HEAD}" in out


def test_no_covering_row_still_refuses_from_the_newest_row(monkeypatch, capsys) -> None:
    newer = "2222222222222222222222222222222222222222"
    _install(
        monkeypatch,
        labels=["risk:T2"],
        comments=[
            _at(OLD, 7103, "2026-12-04T02:00:00Z"),
            _at(newer, 7104, "2026-12-04T03:00:00Z"),
        ],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "stale clearance" in out
    assert newer in out and HEAD in out


def test_the_695_shape_a_rebound_row_beats_a_later_stale_row(monkeypatch, capsys) -> None:
    """#695: comment `7485559722` was edited in place to the new head after a
    later-created row bound the older one. The edit must win."""

    _install(
        monkeypatch,
        labels=["risk:T2"],
        comments=[
            _at(HEAD, 7485559722, "2026-12-07T14:42:31Z"),
            _at(OLD, 7486238402, "2026-12-07T15:05:56Z"),
        ],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "695")

    assert code == 0
    assert f"security row: comment 7485559722 at {HEAD}" in out


def test_short_sha_is_not_a_row(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[_row("abcdef1")])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "40-character" in out


def test_marker_and_header_without_sha_do_not_satisfy(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=["risk:T2"],
        comments=[
            _comment("<!-- security-clear -->", "2026-12-04T03:00:00Z"),
            _comment("Security-clear:", "2026-12-04T03:01:00Z"),
        ],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out


def test_review_commit_id_does_not_satisfy(monkeypatch, capsys) -> None:
    # `_install` raises if `/reviews` is read at all: a re-attached commit_id
    # reports the new head for an old clearance (ADR 0004:31).
    _install(monkeypatch, labels=["risk:T2"], comments=[])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out


def test_row_from_wrong_author_does_not_satisfy(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[_row(HEAD, login="a-passer-by")])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out


def test_t1_not_required(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T1"], comments=[])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert "security row: not required" in out


def _labelled(event: str, label: str, stamp: str) -> dict:
    return {"event": event, "label": {"name": label}, "created_at": stamp}


# --- #409 belt: the changed paths raise the floor -------------------------


def test_floor_promotes_a_declared_t1(monkeypatch, capsys) -> None:
    # #403's shape: the PR edits the gate itself and labels itself risk:T1.
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=[".github/scripts/merge_gate.py"],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out
    assert "risk floor: T2 > declared T1 (.github/scripts/merge_gate.py)" in out
    assert "not required" not in out


def test_the_label_flip_after_review_cannot_lower_the_tier(monkeypatch, capsys) -> None:
    # AC3a: a PR that was risk:T2 in review and is risk:T1 at merge time, while
    # touching an enforcement path, still requires a row. The timeline input is
    # deliberately absent (the fixture raises if reviews are read), so this test
    # stays red if the floor is deleted even when the braces guard is intact.
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=[".github/scripts/merge_gate.py"],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "risk floor: T2 > declared T1" in out
    assert "security row: missing" in out


def test_floor_promotion_passes_and_reports_the_mismatch(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=[".github/workflows/ci.yml"],
        comments=[_row(HEAD)],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert f"security row: comment 7001 at {HEAD}" in out
    assert "risk floor: T2 > declared T1 (.github/workflows/ci.yml)" in out


def test_floor_table_covers_every_enforcement_path() -> None:
    flat = (
        ".github/scripts/merge_gate.py",
        ".github/workflows/ci.yml",
        "scripts/merge-pr.sh",
        "scripts/merge_gate_status.py",
        "scripts/check-verdict.py",
        "scripts/mcp_skip_baseline.py",
        "scripts/secret_canary.sh",
        ".github/CODEOWNERS",
        "Makefile",
        "tests/test_security_row.py",
        "tests/test_review_gate.py",
        "tests/test_review_gate_refs.py",
        "tests/test_ci_required_checks.py",
        "tests/test_ci_mcp_coverage.py",
        "tests/test_merge_gate_veto.py",
        "tests/test_merge_gate_veto_only.py",
        "tests/test_merge_gate_status.py",
    )
    for path in flat:
        assert merge_gate.path_floor([path]) == (2, path)
    # A `**` entry covers new siblings at any depth: a new gate module cannot
    # fall outside the floor by being new.
    nested = ".github/scripts/deep/new_gate.py"
    assert merge_gate.path_floor([nested]) == (2, nested)


def test_floor_match_is_rooted_and_case_sensitive() -> None:
    assert merge_gate.path_floor([".GITHUB/scripts/merge_gate.py"]) == (0, None)
    assert merge_gate.path_floor(["sub/.github/scripts/merge_gate.py"]) == (0, None)
    assert merge_gate.path_floor(["core/janus/server.py"]) == (0, None)


def test_directory_prefix_entry_matches_its_subtree() -> None:
    assert merge_gate.path_matches("tests/helpers/x.py", "tests/")
    assert not merge_gate.path_matches("other/tests/x.py", "tests/")
    assert not merge_gate.path_matches("tests", "tests/")


def test_rename_counts_on_both_paths(monkeypatch, capsys) -> None:
    # Moving a floor file out of the way must not launder the change.
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=[
            {
                "filename": "core/janus/server.py",
                "previous_filename": ".github/scripts/merge_gate.py",
            }
        ],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "risk floor: T2 > declared T1 (.github/scripts/merge_gate.py)" in out


def test_a_deleted_floor_file_still_counts(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=[{"filename": ".github/workflows/ci.yml", "status": "removed"}],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "risk floor: T2 > declared T1 (.github/workflows/ci.yml)" in out


def test_changed_paths_follows_pagination(monkeypatch) -> None:
    pages = {
        1: [{"filename": f"core/f{index}.py"} for index in range(100)],
        2: [{"filename": ".github/scripts/merge_gate.py"}],
    }

    def fake_api(path: str):
        return pages.get(int(path.rsplit("page=", 1)[1]), [])

    monkeypatch.setattr(merge_gate, "_api", fake_api)

    assert ".github/scripts/merge_gate.py" in merge_gate.changed_paths("12")


# --- #409 braces: a downgrade after review, without a floor path ----------


def _flip_fixture(monkeypatch, *, comments=(), review_commit=HEAD) -> None:
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=["core/janus/server.py"],
        timeline=[
            _labelled("unlabeled", "risk:T2", "2026-12-04T01:00:00Z"),
            _labelled("labeled", "risk:T1", RELABELLED_AT),
        ],
        reviews=[
            {"commit_id": review_commit, "submitted_at": REVIEWED_AT, "user": {"login": "r"}}
        ],
        comments=comments,
    )


def test_timeline_flip_requires_a_row_without_a_floor_path(monkeypatch, capsys) -> None:
    # AC3b: core/janus is outside the floor, so the only guard that sees this
    # downgrade is the timeline one. Files here are not a floor path, so this
    # test stays red if the braces are deleted even when the floor is intact.
    _flip_fixture(monkeypatch)

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out
    assert "security tier:" in out
    assert f"{HEAD} was reviewed at {REVIEWED_AT}" in out
    assert f"risk:T1 was applied at {RELABELLED_AT}" in out


def test_a_row_at_head_clears_the_timeline_flip(monkeypatch, capsys) -> None:
    _flip_fixture(monkeypatch, comments=[_row(HEAD)])

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert f"security row: comment 7001 at {HEAD}" in out


def test_timeline_flip_ignores_a_review_on_an_older_head(monkeypatch, capsys) -> None:
    _flip_fixture(monkeypatch, review_commit=OLD)

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert "security row: not required" in out


def test_a_relabel_before_the_review_is_not_a_downgrade(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=["core/janus/server.py"],
        timeline=[
            _labelled("unlabeled", "risk:T2", "2026-12-04T01:00:00Z"),
            _labelled("labeled", "risk:T1", "2026-12-04T02:00:00Z"),
        ],
        reviews=[{"commit_id": HEAD, "submitted_at": RELABELLED_AT, "user": {"login": "r"}}],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert "security row: not required" in out


def test_a_same_second_relabel_after_review_is_a_flip(monkeypatch, capsys) -> None:
    # F1 (#428): `created_at` is second-granular and a scripted relabel does
    # unlabel+label in the same second, so a strict timestamp comparison loses
    # the downgrade. The timeline is ordered; equal seconds must still count.
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=["core/janus/server.py"],
        timeline=[
            _labelled("labeled", "risk:T2", "2026-12-04T19:59:00Z"),
            _labelled("unlabeled", "risk:T2", "2026-12-04T20:00:00Z"),
            _labelled("labeled", "risk:T1", "2026-12-04T20:00:00Z"),
        ],
        reviews=[
            {
                "commit_id": HEAD,
                "submitted_at": "2026-12-04T19:00:00Z",
                "user": {"login": "r"},
            }
        ],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out
    assert "risk:T1 was applied at 2026-12-04T20:00:00Z" in out


def test_a_relabel_ordered_before_the_unlabel_is_not_a_flip(monkeypatch, capsys) -> None:
    # Equal stamps, so only timeline order tells these apart: a `risk:T1`
    # applied before the T2 label is removed is not a downgrade.
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=["core/janus/server.py"],
        timeline=[
            _labelled("labeled", "risk:T1", "2026-12-04T20:00:00Z"),
            _labelled("unlabeled", "risk:T2", "2026-12-04T20:00:00Z"),
        ],
        reviews=[
            {
                "commit_id": HEAD,
                "submitted_at": "2026-12-04T19:00:00Z",
                "user": {"login": "r"},
            }
        ],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert "security row: not required" in out


def test_every_gate_test_file_is_floored() -> None:
    # F2 (#428): the table exists so a gate test cannot be weakened under
    # `risk:T1`, so no gate test may be the exception it forgot. A family
    # assertion, not an appended name: the next `test_merge_gate_*.py` is born
    # floored instead of waiting for someone to remember it.
    families = ("test_merge_gate_*.py", "test_review_gate*.py", "test_check_verdict*.py")
    names = sorted(
        {path.name for family in families for path in (ROOT / "tests").glob(family)}
    )
    assert "test_merge_gate_seat.py" in names
    assert "test_check_verdict.py" in names
    for name in names:
        path = f"tests/{name}"
        assert merge_gate.path_floor([path]) == (2, path), path


# --- #409 AC4: a floor, never a ceiling -----------------------------------


def test_ordinary_t1_pr_is_not_promoted(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=["risk:T1"],
        files=["core/janus/server.py", "docs/REVIEW-CHECKLIST.md"],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 0
    assert "security row: not required" in out


def test_the_floor_is_a_lower_bound_never_a_ceiling() -> None:
    assert merge_gate.declared_tier({"risk:T3"}) == (3, "risk:T3")
    assert merge_gate.path_floor([".github/workflows/ci.yml"]) == (2, ".github/workflows/ci.yml")


def test_a_declared_t3_with_a_floor_path_still_needs_its_row(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=["risk:T3"],
        files=[".github/workflows/ci.yml"],
        comments=[],
    )

    code, out, _err = _run(monkeypatch, capsys, "--veto-only", "--require-security-row", "--pr", "12")

    assert code == 1
    assert "security row: missing" in out
    # The floor did not lower the declared tier, so there is no mismatch line.
    assert "risk floor:" not in out



def test_merge_pr_passes_the_flag_before_the_merge() -> None:
    script = (ROOT / "scripts" / "merge-pr.sh").read_text(encoding="utf-8")
    # The veto runs the verified copy with both flags on one command line, and
    # it runs before the merge command is built.
    assert "--veto-only --require-security-row --pr" in script
    assert script.index("--require-security-row") < script.index("gh pr merge")


def test_wrapper_does_not_merge_when_the_row_gate_fails(tmp_path: Path) -> None:
    # Fail only when the row gate is actually invoked, so this run proves the
    # wrapper propagates *that* failure rather than the veto's or the rollup's.
    result, log = merge_pr_fixture.run(tmp_path, fail_match="--require-security-row")

    assert result.returncode != 0
    assert "security veto refused" in result.stderr
    assert "pr merge" not in log


def test_the_merge_record_template_names_the_row() -> None:
    checklist = (ROOT / "docs" / "REVIEW-CHECKLIST.md").read_text(encoding="utf-8")
    assert "security row: comment" in checklist
    assert "risk:T2`/`risk:T3" in checklist
    adr = (ROOT / "docs" / "adr" / "0004-merge-decision.md").read_text(encoding="utf-8")
    assert "require-security-row" in adr


# --- #454: the required check evaluates the row without an operator flag ----

def _run_as_required_check(monkeypatch, capsys) -> tuple[int, str, str]:
    """Drive the no-argument path the workflow actually runs.

    No `--require-security-row`, no `--veto-only`, `PR` in the environment: this
    is the shape the `merge-gate` required check uses, so a row that only holds
    when an operator passes a flag must fail here.
    """

    monkeypatch.setattr(sys, "argv", ["merge_gate.py"])
    monkeypatch.setenv("PR", "12")
    monkeypatch.setattr(merge_gate, "evaluate", lambda: (True, "review gate: PASS"))
    monkeypatch.setattr(merge_gate, "_tests_ok", lambda _head: True)
    code = 0
    try:
        merge_gate.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_required_check_requires_the_row_for_a_tiered_pr(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[])

    code, out, _err = _run_as_required_check(monkeypatch, capsys)

    assert code == 1, "a T2 PR with no clearance row passed the required check"
    assert "security row: missing" in out
    assert "merge gate: PASS" not in out


def test_required_check_accepts_a_row_bound_to_the_head(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[_row(HEAD)])

    code, out, _err = _run_as_required_check(monkeypatch, capsys)

    assert code == 0
    assert f"security row: comment 7001 at {HEAD}" in out
    assert f"merge gate: PASS on {HEAD[:7]}" in out


def test_required_check_refuses_a_row_at_another_head(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T3"], comments=[_row(OLD)])

    code, out, _err = _run_as_required_check(monkeypatch, capsys)

    assert code == 1
    assert OLD in out and HEAD in out


def test_required_check_treats_t3_like_t2(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T3"], comments=[])

    code, out, _err = _run_as_required_check(monkeypatch, capsys)

    assert code == 1
    assert "security row: missing" in out


def test_required_check_leaves_a_t1_pr_alone(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T1"], comments=[])

    code, out, _err = _run_as_required_check(monkeypatch, capsys)

    assert code == 0
    assert "security row: not required" in out
    assert f"merge gate: PASS on {HEAD[:7]}" in out


def test_required_check_ignores_a_row_from_outside_the_allowlist(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[_row(HEAD, login="stranger")])

    code, out, _err = _run_as_required_check(monkeypatch, capsys)

    assert code == 1
    assert "security row: missing" in out


# --- #454: a row comment re-runs the PR-attached run, never makes a check ----

def _comment_env(monkeypatch, *, login: str = "HugoXK", body: str) -> None:
    monkeypatch.setenv("PR", "12")
    monkeypatch.setenv("COMMENT_LOGIN", login)
    monkeypatch.setenv("COMMENT_BODY", body)


def test_comment_rerun_skips_a_login_outside_the_allowlist(monkeypatch, capsys) -> None:
    calls: list[str] = []
    monkeypatch.setattr(merge_gate, "_api", lambda path: calls.append(path))
    monkeypatch.setattr(merge_gate, "_post", lambda path: calls.append(f"POST {path}"))
    _comment_env(monkeypatch, login="stranger", body=f"Security: no blocker at {HEAD}")

    merge_gate.rerun_from_comment()

    assert "not in SECURITY_LOGINS" in capsys.readouterr().out
    assert calls == [], "a stranger's comment spent a re-run"


def test_comment_rerun_skips_a_comment_that_is_not_a_row(monkeypatch, capsys) -> None:
    calls: list[str] = []
    monkeypatch.setattr(merge_gate, "_api", lambda path: calls.append(path))
    monkeypatch.setattr(merge_gate, "_post", lambda path: calls.append(f"POST {path}"))
    _comment_env(monkeypatch, body=f"Thanks — `Security: no blocker at {HEAD}` looks right")

    merge_gate.rerun_from_comment()

    assert "not a security row" in capsys.readouterr().out
    assert calls == []


def test_comment_rerun_reruns_the_pull_request_run_for_the_head(monkeypatch, capsys) -> None:
    queries: list[str] = []

    def fake_api(path: str):
        if path == "/pulls/12":
            return {"head": {"sha": HEAD}}
        queries.append(path)
        return {"workflow_runs": [{"id": 999, "head_sha": HEAD}]}

    posted: list[str] = []
    monkeypatch.setattr(merge_gate, "_api", fake_api)
    monkeypatch.setattr(merge_gate, "_post", lambda path: posted.append(path))
    _comment_env(monkeypatch, body=f"Security: no blocker at {HEAD}")

    merge_gate.rerun_from_comment()

    assert queries == [
        f"/actions/workflows/merge-gate.yml/runs?head_sha={HEAD}"
        "&event=pull_request&per_page=1"
    ], "the runs query must name the resolved head and the pull_request event"
    assert posted == ["/actions/runs/999/rerun"]
    out = capsys.readouterr().out
    assert f"head {HEAD}" in out and "run 999" in out


def test_comment_rerun_names_a_missing_pull_request_run(monkeypatch) -> None:
    def fake_api(path: str):
        if path == "/pulls/12":
            return {"head": {"sha": HEAD}}
        return {"workflow_runs": []}

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    monkeypatch.setattr(merge_gate, "_post", lambda path: (_ for _ in ()).throw(AssertionError(path)))
    _comment_env(monkeypatch, body=f"Security: no blocker at {HEAD}")

    try:
        merge_gate.rerun_from_comment()
    except SystemExit as exc:
        message = str(exc.code)
    else:  # pragma: no cover - the assertion below is the report
        raise AssertionError("no pull_request run did not fail the step")

    assert "no pull_request run exists" in message
    assert HEAD in message


# --- readers must reach the real end or refuse ------------------------------


def test_a_floor_path_on_the_eleventh_file_page_raises_the_tier(monkeypatch) -> None:
    pages = {
        page: [{"filename": f"core/f{page}_{index}.py"} for index in range(100)]
        for page in range(1, 11)
    }
    pages[11] = [{"filename": ".github/scripts/merge_gate.py"}]

    def fake_api(path: str):
        if "/files" in path:
            return pages.get(int(path.rsplit("page=", 1)[1]), [])
        if path.startswith("/pulls/"):
            return {
                "user": {"login": "HugoXK"},
                "head": {"sha": HEAD},
                "labels": [{"name": "risk:T1"}],
            }
        if "/reviews" in path:
            raise AssertionError("the floor must settle the tier before reviews")
        if "/timeline" in path:
            return []
        if "/comments" in path:
            return []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)

    assert ".github/scripts/merge_gate.py" in merge_gate.changed_paths("12")
    ok, detail = merge_gate.security_row("12")
    assert ok is False
    assert "risk floor: T2 > declared T1 (.github/scripts/merge_gate.py)" in detail


def test_a_floor_path_after_the_thirtieth_file_page_is_refused(monkeypatch) -> None:
    filler = [{"filename": f"core/f{index}.py"} for index in range(100)]

    def fake_api(path: str):
        if "/files" in path:
            page = int(path.rsplit("page=", 1)[1])
            if page <= 30:
                return filler
            if page == 31:
                return [{"filename": ".github/scripts/merge_gate.py"}]
            return []
        if path.startswith("/pulls/"):
            return {
                "user": {"login": "HugoXK"},
                "head": {"sha": HEAD},
                "labels": [{"name": "risk:T1"}],
            }
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)

    ok, detail = merge_gate.security_row("12")
    assert ok is False
    assert "pagination cap exceeded; the complete list was not read" in detail


def test_a_post_review_downgrade_after_the_twentieth_timeline_page_is_refused(
    monkeypatch,
) -> None:
    filler = [
        {"event": "commented", "created_at": "2026-12-04T00:00:00Z"}
        for _ in range(100)
    ]
    late_flip = [
        {
            "event": "unlabeled",
            "label": {"name": "risk:T2"},
            "created_at": "2026-12-04T02:30:00Z",
        },
        {
            "event": "labeled",
            "label": {"name": "risk:T1"},
            "created_at": "2026-12-04T03:00:00Z",
        },
    ]

    def fake_api(path: str):
        if "/files" in path:
            return [{"filename": "core/janus/server.py"}]
        if path.startswith("/pulls/"):
            return {
                "user": {"login": "HugoXK"},
                "head": {"sha": HEAD},
                "labels": [{"name": "risk:T1"}],
            }
        if "/timeline" in path:
            page = int(path.rsplit("page=", 1)[1])
            if page <= 20:
                return filler
            if page == 21:
                return late_flip
            return []
        if "/reviews" in path:
            raise AssertionError("the timeline cap must refuse before reviews")
        if "/comments" in path:
            return []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(merge_gate, "_api", fake_api)

    ok, detail = merge_gate.security_row("12")
    assert ok is False
    assert "pagination cap exceeded; the complete list was not read" in detail
