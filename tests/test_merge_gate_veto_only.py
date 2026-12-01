"""The wrapper must re-read the live security veto immediately before merging.

`pull_request`/`pull_request_review` are the only events that run the gate, and
neither fires for a `security-block` label or comment. The cached required
checks therefore stay green while a live veto exists. These tests pin the new
`--veto-only` mode and its position between the check-run read and the merge.

The fixture helpers and `merge_gate` module are imported from
`tests/test_merge_gate_veto.py` so the veto rules are exercised through the same
harness, not a second copy.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_merge_gate_veto import HEAD, _comment, _install, merge_gate

ROOT = Path(__file__).resolve().parents[1]


def _argv(monkeypatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["merge_gate.py", *args])


def _run(capsys) -> tuple[int, str, str]:
    code = 0
    try:
        merge_gate.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_veto_only_refuses_a_block_posted_after_the_verdict(monkeypatch, capsys) -> None:
    # The card's exact scenario: green head, verdict at 03:50, block at 04:00.
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Review: PASS at abcdef1", "2026-11-30T03:50:00Z"),
            _comment("Security: block at abcdef1", "2026-11-30T04:00:00Z"),
        ],
        timeline=[],
    )
    _argv(monkeypatch, "--veto-only", "--pr", "12")

    code, out, _err = _run(capsys)

    assert code == 1
    assert "block" in out


def test_veto_only_lifts_a_block_cleared_afterwards(monkeypatch, capsys) -> None:
    _install(
        monkeypatch,
        labels=[],
        comments=[
            _comment("Security: block at abcdef1", "2026-11-30T04:00:00Z"),
            _comment("Security: no blocker at abcdef1", "2026-11-30T04:05:00Z"),
        ],
        timeline=[],
    )
    _argv(monkeypatch, "--veto-only", "--pr", "12")

    code, out, _err = _run(capsys)

    assert code == 0
    assert "merge veto: clear" in out


def test_veto_only_with_no_block_is_clear(monkeypatch, capsys) -> None:
    _install(monkeypatch, labels=[], comments=[], timeline=[])
    _argv(monkeypatch, "--veto-only", "--pr", "12")

    code, out, _err = _run(capsys)

    assert code == 0
    assert "merge veto: clear" in out


def test_veto_only_fails_closed_when_the_api_raises(monkeypatch, capsys) -> None:
    def boom(path: str):
        raise RuntimeError("api unavailable")

    monkeypatch.setattr(merge_gate, "_api", boom)
    _argv(monkeypatch, "--veto-only", "--pr", "12")

    code, _out, err = _run(capsys)

    assert code != 0
    assert "could not evaluate" in err
    assert "api unavailable" in err


def test_veto_only_fails_closed_without_gh_repo(monkeypatch, capsys) -> None:
    # Use the real `_api`: it reads GH_REPO before any request is made.
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.setenv("GH_TOKEN", "token")
    _argv(monkeypatch, "--veto-only", "--pr", "12")

    code, _out, err = _run(capsys)

    assert code != 0
    assert "GH_REPO" in err


def test_veto_only_requires_a_pr_number(monkeypatch, capsys) -> None:
    monkeypatch.setattr(merge_gate, "_api", lambda path: pytest.fail("no call"))
    _argv(monkeypatch, "--veto-only")

    code, _out, err = _run(capsys)

    assert code != 0
    assert "--pr" in err


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _wrapper_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Real merge-pr.sh + merge_gate_status.py, fake gh/python3, one log."""

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts" / "merge-pr.sh", scripts / "merge-pr.sh")
    shutil.copy(ROOT / "scripts" / "merge_gate_status.py", scripts / "merge_gate_status.py")
    github_scripts = tmp_path / ".github" / "scripts"
    github_scripts.mkdir(parents=True)
    # Never executed: the fake python3 intercepts it by argv.
    (github_scripts / "merge_gate.py").write_text("# stub\n", encoding="utf-8")

    checks = tmp_path / "checks.json"
    checks.write_text(
        json.dumps(
            {
                "check_runs": [
                    {
                        "name": name,
                        "status": "completed",
                        "conclusion": "success",
                        "completed_at": f"2026-11-30T0{index}:00:00Z",
                    }
                    for index, name in enumerate(
                        ("tests-ok", "review-gate", "merge-gate"), start=1
                    )
                ]
            }
        ),
        encoding="utf-8",
    )
    log = tmp_path / "gh.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    _write_executable(
        bin_dir / "gh",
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
    _write_executable(
        bin_dir / "python3",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'case "$*" in\n'
        '  *merge_gate.py*--veto-only*) exit "${VETO_RC:-0}" ;;\n'
        "esac\n"
        'exec "$REAL_PYTHON" "$@"\n',
    )
    return bin_dir, log, checks


def _run_wrapper(tmp_path: Path, veto_rc: int) -> tuple[subprocess.CompletedProcess[str], str]:
    bin_dir, log, checks = _wrapper_fixture(tmp_path)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO": "owner/repo",
        "GH_TOKEN": "token",
        "GH_LOG": str(log),
        "GH_HEAD": HEAD,
        "GH_CHECKS": str(checks),
        "VETO_RC": str(veto_rc),
        "REAL_PYTHON": sys.executable,
    }
    result = subprocess.run(
        ["bash", str(tmp_path / "scripts" / "merge-pr.sh"), "12"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, log.read_text(encoding="utf-8") if log.exists() else ""


def test_wrapper_does_not_merge_when_the_veto_fails(tmp_path: Path) -> None:
    result, log = _run_wrapper(tmp_path, veto_rc=1)

    assert result.returncode != 0
    assert "pr merge" not in log
    assert "check-runs" in log


def test_wrapper_merges_only_after_a_clear_veto(tmp_path: Path) -> None:
    result, log = _run_wrapper(tmp_path, veto_rc=0)

    assert result.returncode == 0, result.stderr
    lines = log.splitlines()
    check_index = next(i for i, line in enumerate(lines) if "check-runs" in line)
    merge_index = next(i for i, line in enumerate(lines) if line.startswith("pr merge"))
    assert merge_index > check_index
