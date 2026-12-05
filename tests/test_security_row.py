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

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests.test_merge_gate_veto import HEAD, _comment, merge_gate
from tests.test_merge_gate_veto_only import _write_executable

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


def _row(sha: str, login: str = "HugoXK", stamp: str = "2026-12-04T03:00:00Z") -> dict:
    comment = _comment(f"Security: no blocker at {sha}", stamp, login)
    comment["id"] = 7001
    return comment


def test_row_bound_to_head_passes(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=["risk:T2"], comments=[_row(HEAD)])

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
        "scripts/secret_canary.sh",
        ".github/CODEOWNERS",
        "Makefile",
        "tests/test_security_row.py",
        "tests/test_review_gate.py",
        "tests/test_review_gate_refs.py",
        "tests/test_ci_required_checks.py",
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
    gate = next(
        line
        for line in script.splitlines()
        if "merge_gate.py" in line and "--veto-only" in line
    )
    assert "--require-security-row" in gate
    assert script.index("--require-security-row") < script.index("gh pr merge")


def test_wrapper_does_not_merge_when_the_row_gate_fails(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "gh.log"
    checks = tmp_path / "checks.json"
    checks.write_text(
        '{"check_runs": [{"name": "tests-ok", "status": "completed", '
        '"conclusion": "success", "completed_at": "2026-12-04T02:00:00Z"}]}',
        encoding="utf-8",
    )
    _write_executable(
        bindir / "gh",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$GH_LOG"\n'
        'case "$*" in\n'
        '  "pr view "*) echo "$GH_HEAD" ;;\n'
        '  api*check-runs*) cat "$GH_CHECKS" ;;\n'
        '  "pr merge "*) ;;\n'
        '  *) echo "unexpected gh: $*" >&2; exit 2 ;;\n'
        "esac\n",
    )
    # Fail only when the row gate is actually invoked, so this run proves the
    # wrapper propagates *that* failure rather than the veto's.
    _write_executable(
        bindir / "python3",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'case "$*" in\n'
        '  *--require-security-row*) echo "security row: missing" >&2; exit 9 ;;\n'
        "esac\n"
        'exec "$REAL_PYTHON" "$@"\n',
    )
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "REPO": "owner/repo",
        "GH_TOKEN": "token",
        "GH_LOG": str(log),
        "GH_HEAD": HEAD,
        "GH_CHECKS": str(checks),
        "REAL_PYTHON": sys.executable,
    }
    script = ROOT / "scripts" / "merge-pr.sh"
    target = tmp_path / "scripts"
    target.mkdir()
    shutil.copy(script, target / "merge-pr.sh")
    shutil.copy(ROOT / "scripts" / "merge_gate_status.py", target / "merge_gate_status.py")

    result = subprocess.run(
        ["bash", str(target / "merge-pr.sh"), "12"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    assert "pr merge" not in log.read_text(encoding="utf-8")


def test_the_merge_record_template_names_the_row() -> None:
    checklist = (ROOT / "docs" / "REVIEW-CHECKLIST.md").read_text(encoding="utf-8")
    assert "Security-row:" in checklist
    assert "risk:T2`/`risk:T3" in checklist
    adr = (ROOT / "docs" / "adr" / "0004-merge-decision.md").read_text(encoding="utf-8")
    assert "require-security-row" in adr


# --- #454: the required check runs with no arguments -------------------------
#
# `merge-gate` in branch protection runs `python3 .github/scripts/merge_gate.py`
# with no flags, and the old boolean made that path skip `security_row()`; only
# the local wrapper passed `--require-security-row`. These tests drive `main()`
# with no arguments so re-introducing the argv-only switch turns them red.


def _install_no_arg(monkeypatch, **kwargs) -> None:
    _install(monkeypatch, **kwargs)
    monkeypatch.setattr(merge_gate, "evaluate", lambda: (True, "tests-ok: green"))
    monkeypatch.setattr(merge_gate, "_tests_ok", lambda head: True)
    monkeypatch.setenv("PR", "13")


def test_no_argument_run_requires_the_row(monkeypatch, capsys) -> None:
    _install_no_arg(monkeypatch, labels=["risk:T2"], comments=[])

    code, out, _err = _run(monkeypatch, capsys)

    assert code == 1
    assert "security row: missing for head" in out


def test_no_argument_run_passes_with_a_row_at_the_head(monkeypatch, capsys) -> None:
    _install_no_arg(monkeypatch, labels=["risk:T2"], comments=[_row(HEAD)])

    code, out, _err = _run(monkeypatch, capsys)

    assert code == 0
    assert f"security row: comment 7001 at {HEAD}" in out


def test_no_argument_run_refuses_a_row_at_another_head(monkeypatch, capsys) -> None:
    _install_no_arg(monkeypatch, labels=["risk:T2"], comments=[_row(OLD)])

    code, out, _err = _run(monkeypatch, capsys)

    assert code == 1
    assert "stale clearance" in out


def test_no_argument_run_leaves_an_ordinary_pr_alone(monkeypatch, capsys) -> None:
    _install_no_arg(monkeypatch, labels=["risk:T1"], comments=[])

    code, out, _err = _run(monkeypatch, capsys)

    assert code == 0
    assert "security row: not required" in out


def test_no_argument_run_treats_t3_like_t2(monkeypatch, capsys) -> None:
    _install_no_arg(monkeypatch, labels=["risk:T3"], comments=[])

    code, out, _err = _run(monkeypatch, capsys)

    assert code == 1
    assert "security row: missing for head" in out


def test_no_argument_run_ignores_a_row_from_outside_security_logins(
    monkeypatch, capsys
) -> None:
    _install_no_arg(
        monkeypatch,
        labels=["risk:T2"],
        comments=[_row(HEAD, login="someone-else")],
    )

    code, out, _err = _run(monkeypatch, capsys)

    assert code == 1
    assert "security row: missing for head" in out


def test_required_check_does_not_gate_the_row_on_argv() -> None:
    """The no-arg path must not be switchable by a flag (#454)."""

    source = (ROOT / ".github" / "scripts" / "merge_gate.py").read_text(encoding="utf-8")
    assert '"--require-security-row" in argv' not in source
    assert "require_row = True" in source


# --- #454: a security-row comment re-runs the PR-attached run ----------------

ROW_BODY = f"Security: no blocker at {HEAD}"


def _install_rerun(monkeypatch, *, login="HugoXK", body=ROW_BODY, runs=None, head=HEAD):
    calls: dict[str, list[str]] = {"get": [], "post": []}

    def fake_api(path: str):
        calls["get"].append(path)
        if path.startswith("/pulls/"):
            return {"head": {"sha": head}, "user": {"login": "HugoXK"}, "labels": []}
        if path.startswith("/actions/workflows/merge-gate.yml/runs"):
            rows = [{"id": 4242, "head_sha": head}] if runs is None else runs
            return {"workflow_runs": rows}
        raise AssertionError(f"unexpected path: {path}")

    def fake_post(path: str):
        calls["post"].append(path)
        return {}

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    monkeypatch.setattr(merge_gate, "_post", fake_post)
    monkeypatch.setenv("PR", "77")
    monkeypatch.setenv("COMMENT_LOGIN", login)
    monkeypatch.setenv("COMMENT_BODY", body)
    return calls


def test_row_comment_reruns_the_pr_attached_run(monkeypatch, capsys) -> None:
    calls = _install_rerun(monkeypatch)

    code, out, _err = _run(monkeypatch, capsys, "--rerun-on-comment")

    assert code == 0
    assert f"merge-gate rerun: head {HEAD} run 4242" in out
    assert calls["post"] == ["/actions/runs/4242/rerun"]
    query = next(path for path in calls["get"] if "/actions/workflows/" in path)
    assert "event=pull_request" in query
    assert f"head_sha={HEAD}" in query


def test_comment_from_outside_security_logins_does_not_rerun(monkeypatch, capsys) -> None:
    calls = _install_rerun(monkeypatch, login="drive-by")

    code, out, _err = _run(monkeypatch, capsys, "--rerun-on-comment")

    assert code == 0
    assert "skipped" in out and "SECURITY_LOGINS" in out
    assert calls["post"] == []


def test_prose_comment_does_not_rerun(monkeypatch, capsys) -> None:
    calls = _install_rerun(monkeypatch, body="looks good to me\n\nSecurity: no blocker")

    code, out, _err = _run(monkeypatch, capsys, "--rerun-on-comment")

    assert code == 0
    assert "skipped" in out
    assert calls["post"] == []


def test_rerun_fails_when_no_pull_request_run_exists(monkeypatch, capsys) -> None:
    calls = _install_rerun(monkeypatch, runs=[])

    code, _out, err = _run(monkeypatch, capsys, "--rerun-on-comment")

    assert code == 1
    assert "no pull_request merge-gate run" in err
    assert calls["post"] == []


def test_rerun_refuses_a_run_for_another_head(monkeypatch, capsys) -> None:
    other = "2" * 40
    calls = _install_rerun(monkeypatch, runs=[{"id": 7, "head_sha": other}])

    code, _out, err = _run(monkeypatch, capsys, "--rerun-on-comment")

    assert code == 1
    assert "expected" in err
    assert calls["post"] == []
