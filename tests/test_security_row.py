"""A `risk:T2`/`risk:T3` merge must cite a Security row bound to its head (#395).

`security_veto()` refuses only a live block, so a T2 PR with no row at all merged
through the sanctioned path (three of them on 2026-12-03). The row is the
production sentence, first line, full head, from a login in `SECURITY_LOGINS`;
markers and headers lift a veto but cannot name a head, so they never satisfy it.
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


def _install(monkeypatch, *, labels=(), comments=(), reviews=None) -> None:
    def fake_api(path: str):
        if "/reviews" in path:
            if reviews is None:
                raise AssertionError("the row gate must never read reviews")
            return reviews
        if path.startswith("/pulls/"):
            return {
                "user": {"login": "HugoXK"},
                "head": {"sha": HEAD},
                "labels": [{"name": name} for name in labels],
            }
        if "/timeline" in path:
            return []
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
