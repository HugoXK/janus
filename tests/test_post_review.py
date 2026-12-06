"""``scripts/post-review.sh``: a red checker means no review POST (#559 item 5).

The host-side wrapper that posts a verdict must first run ``check-verdict`` on
the current head; a refusal prints the rc and the head and never reaches
``gh api .../reviews``. A green run POSTs exactly one review and prints the line
the merge record can quote. No network: the fake ``gh`` records the argv and the
fake ``python3`` stands in for the checker.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "post-review.sh"

HEAD = "a" * 40
MOVED = "b" * 40

FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$GH_LOG"
case "$*" in
  "pr view "*"--json headRefOid"*)
    if [ -n "${GH_MOVED:-}" ]; then
      count=$(( $(cat "$GH_COUNT" 2>/dev/null || echo 0) + 1 ))
      printf '%s' "$count" > "$GH_COUNT"
      if [ "$count" -gt 1 ]; then echo "$GH_MOVED"; exit 0; fi
    fi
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

FAKE_PY = """#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  *"check-verdict.py"*)
    if [ "${PY_RC:-0}" -ne 0 ]; then
      echo "DO NOT MERGE: verdict check failed"
      exit "$PY_RC"
    fi
    echo "MERGE OK: owner/repo #7 at aaaaaaaaaaaa"
    exit 0 ;;
esac
exec "$REAL_PYTHON" "$@"
"""


def _write(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(tmp_path: Path, *, py_rc: int = 0, moved: str = "", post_fail: bool = False, body: str = "Verdict: PASS\nSeat-token: " + "c" * 32 + "\n"):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _write(bin_dir / "gh", FAKE_GH)
    _write(bin_dir / "python3", FAKE_PY)
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / "scripts" / "post-review.sh").write_text(SCRIPT.read_text(), encoding="utf-8")
    (checkout / "scripts" / "post-review.sh").chmod(0o755)
    (checkout / "scripts" / "check-verdict.py").write_text("", encoding="utf-8")
    body_file = tmp_path / "verdict.md"
    body_file.write_text(body, encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO": "owner/repo",
        "GH_TOKEN": "token",
        "GH_LOG": str(tmp_path / "gh.log"),
        "GH_POSTED": str(tmp_path / "posted.json"),
        "GH_COUNT": str(tmp_path / "count"),
        "GH_HEAD": HEAD,
        "PY_RC": str(py_rc),
        "REAL_PYTHON": os.sys.executable,
        "TMPDIR": str(tmp_path),
    }
    if moved:
        env["GH_MOVED"] = moved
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
    return result, log


def _posts(log: str) -> list[str]:
    return [line for line in log.splitlines() if line.startswith("api --method POST")]


def test_a_red_checker_posts_nothing(tmp_path) -> None:
    result, log = _run(tmp_path, py_rc=1)

    assert result.returncode != 0
    assert _posts(log) == []
    assert "check-verdict rc=1" in result.stderr
    assert HEAD in result.stderr
    assert "no review posted" in result.stderr


def test_a_green_checker_posts_exactly_one_review(tmp_path) -> None:
    result, log = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert len(_posts(log)) == 1
    assert f"review 4242 at {HEAD} via check-verdict rc=0" in result.stdout


def test_a_head_that_moves_while_the_checker_runs_posts_nothing(tmp_path) -> None:
    result, log = _run(tmp_path, moved=MOVED)

    assert result.returncode != 0
    assert _posts(log) == []
    assert "head moved" in result.stderr
    assert MOVED in result.stderr


def test_a_failed_post_is_nonzero(tmp_path) -> None:
    result, log = _run(tmp_path, post_fail=True)

    assert result.returncode != 0
    assert len(_posts(log)) == 1
    assert "no review posted" in result.stderr


def test_an_empty_body_is_refused_before_any_gh_call(tmp_path) -> None:
    result, log = _run(tmp_path, body="")

    assert result.returncode == 2
    assert log == ""
    assert "missing or empty" in result.stderr
