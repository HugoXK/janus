"""``scripts/post-review.sh``: one review POST, and no circular gate (#559 R1).

The wrapper must not gate the POST on ``check-verdict``: that checker reads the
verdicts, so a head with no verdict is red by construction and the first verdict
makes it red again through the duplicate rule. The tests prove the wrapper
posts at a head with no verdict, that a failing ``check-verdict`` binary is
never invoked, and that the real refusals (empty body, a body that names another
head, an unreadable head, a failed POST) still keep the review off the wire. No
network: the fake ``gh`` records the argv.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "post-review.sh"

HEAD = "a" * 40

FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$GH_LOG"
case "$*" in
  "pr view "*"--json headRefOid"*)
    if [ -n "${GH_NO_HEAD:-}" ]; then echo ""; exit 0; fi
    echo "$GH_HEAD" ;;
  "api --method POST "*"/pulls/"*"/reviews --input -")
    cat > "$GH_POSTED"
    if [ -n "${GH_POST_FAIL:-}" ]; then
      echo "gh: review POST failed" >&2
      exit 1
    fi
    echo '{"id": 4242, "state": "APPROVED"}' ;;
  *)
    echo "unexpected gh: $*" >&2
    exit 2 ;;
esac
"""

# Stands in for any ``python3`` the wrapper might shell out to. It records the
# call and fails: a ``check-verdict`` invocation must never happen before the
# POST, so this file has to stay empty.
FAKE_PY = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$GH_PY_LOG"
exit 1
"""


def _write(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(
    tmp_path: Path,
    *,
    no_head: bool = False,
    post_fail: bool = False,
    body: str = f"Verdict: PASS at {HEAD}\nSeat-token: " + "c" * 32 + "\n",
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _write(bin_dir / "gh", FAKE_GH)
    _write(bin_dir / "python3", FAKE_PY)
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / "scripts" / "post-review.sh").write_text(SCRIPT.read_text(), encoding="utf-8")
    (checkout / "scripts" / "post-review.sh").chmod(0o755)
    body_file = tmp_path / "verdict.md"
    body_file.write_text(body, encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO": "owner/repo",
        "GH_TOKEN": "token",
        "GH_LOG": str(tmp_path / "gh.log"),
        "GH_POSTED": str(tmp_path / "posted.json"),
        "GH_PY_LOG": str(tmp_path / "python.log"),
        "GH_HEAD": HEAD,
    }
    if no_head:
        env["GH_NO_HEAD"] = "1"
    if post_fail:
        env["GH_POST_FAIL"] = "1"
    import subprocess

    result = subprocess.run(
        ["bash", str(checkout / "scripts" / "post-review.sh"), "7", "--body-file", str(body_file)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    log = (tmp_path / "gh.log").read_text() if (tmp_path / "gh.log").exists() else ""
    py_log = (tmp_path / "python.log").read_text() if (tmp_path / "python.log").exists() else ""
    return result, log, py_log


def _posts(log: str) -> list[str]:
    return [line for line in log.splitlines() if line.startswith("api --method POST")]


def test_a_head_with_no_verdict_still_gets_the_review_posted(tmp_path) -> None:
    """The gate is circular, so it is gone: no verdict is no reason to refuse."""

    result, log, py_log = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert py_log == "", py_log  # check-verdict is never invoked before the POST
    assert len(_posts(log)) == 1
    assert f"review 4242 at {HEAD}" in result.stdout
    posted = (tmp_path / "posted.json").read_text()
    assert '"event":"APPROVE"' in posted


def test_the_review_is_posted_at_the_head_that_was_read(tmp_path) -> None:
    result, log, _ = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert len([line for line in log.splitlines() if line.startswith("pr view")]) == 1


def test_an_unreadable_head_is_refused_before_the_post(tmp_path) -> None:
    result, log, _ = _run(tmp_path, no_head=True)

    assert result.returncode != 0
    assert _posts(log) == []
    assert "no headRefOid" in result.stderr


def test_a_body_that_names_another_head_is_refused(tmp_path) -> None:
    """The POST is bound to the live head by the body itself, not by a checker."""

    result, log, py_log = _run(tmp_path, body=f"Verdict: PASS at {'b' * 40}\n")

    assert result.returncode != 0
    assert py_log == "", py_log
    assert _posts(log) == []
    assert "does not name" in result.stderr
    assert HEAD in result.stderr


def test_a_failed_post_is_nonzero(tmp_path) -> None:
    result, log, _ = _run(tmp_path, post_fail=True)

    assert result.returncode != 0
    assert len(_posts(log)) == 1
    assert "no review posted" in result.stderr


def test_an_empty_body_is_refused_before_any_gh_call(tmp_path) -> None:
    result, log, _ = _run(tmp_path, body="")

    assert result.returncode == 2
    assert log == ""
    assert "missing or empty" in result.stderr
