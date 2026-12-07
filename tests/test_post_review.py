"""``scripts/post-review.sh``: one review POST, and no circular gate (#559 R1).

The wrapper must not gate the POST on ``check-verdict``: that checker reads the
verdicts, so a head with no verdict is red by construction and the first verdict
makes it red again through the duplicate rule. The tests prove the wrapper
posts at a head with no verdict, that ``check-verdict`` is never invoked, and
that the real refusals (empty body, a body that binds another head, an unreadable
head, a failed POST) still keep the review off the wire. No network: the fake
``gh`` records the argv.

Head binding is the gate's rule on both sides (#669): a head that appears only
inside a fenced block or a ``>`` quote binds nothing, and the wrapper refuses it
instead of posting a review the gate will never count. The POST pins that head
as ``commit_id`` and re-reads it just before posting (#679), so a push in the
window cannot attach the review to a head the verdict line never names.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "post-review.sh"
GATE = REPO_ROOT / ".github" / "scripts"

HEAD = "a" * 40

#: One entry per body shape the wrapper and the gate must agree on. Adding a
#: shape is one line here, and the parity test below covers it by construction.
PARITY_BODIES = {
    "adjacent": f"Verdict: PASS at {HEAD}\n",
    "request-changes": f"Verdict: REQUEST_CHANGES at {HEAD}\n",
    "fenced-only": f"Verdict: PASS\n\n```text\ngated head {HEAD}\n```\n",
    "quoted-only": f"Verdict: PASS\n\n> gated head {HEAD}\n",
    "short-sha": f"Verdict: PASS at {HEAD[:7]}\n",
    "old-head": f"Verdict: PASS at {'b' * 40}\n",
    "verdict-in-fence": f"```text\nVerdict: PASS at {HEAD}\n```\n",
    "sha-on-next-line": f"Verdict: PASS\n{HEAD}\n",
}

FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$GH_LOG"
case "$*" in
  "pr view "*"--json headRefOid"*)
    if [ -n "${GH_NO_HEAD:-}" ]; then echo ""; exit 0; fi
    n="$(cat "$GH_VIEW_COUNT" 2>/dev/null || echo 0)"
    n=$((n + 1))
    printf '%s\n' "$n" > "$GH_VIEW_COUNT"
    if [ -n "${GH_HEAD_2:-}" ] && [ "$n" -ge 2 ]; then echo "$GH_HEAD_2"; else echo "$GH_HEAD"; fi ;;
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

# Stands in for ``python3``: it records the call, then runs the real interpreter.
# The binding check legitimately needs ``python3`` now (#669, the gate parser), so
# what this log proves is narrower and still the point: ``check-verdict`` is never
# invoked before the POST, which is what #559 R1 forbade.
FAKE_PY = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$GH_PY_LOG"
exec "$REAL_PYTHON" "$@"
"""


def _write(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(
    tmp_path: Path,
    *,
    no_head: bool = False,
    post_fail: bool = False,
    head_after: str | None = None,
    body: str = f"Verdict: PASS at {HEAD}\nSeat-token: " + "c" * 32 + "\n",
    argv: list[str] | None = None,
    event: str | None = None,
    dry_run: bool = False,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _write(bin_dir / "gh", FAKE_GH)
    _write(bin_dir / "python3", FAKE_PY)
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / "scripts" / "post-review.sh").write_text(SCRIPT.read_text(), encoding="utf-8")
    (checkout / "scripts" / "post-review.sh").chmod(0o755)
    # The wrapper binds the body with the gate's own parser (#669), so the
    # checkout has to carry the parser the gate runs.
    gate = checkout / ".github" / "scripts"
    gate.mkdir(parents=True, exist_ok=True)
    for name in ("review_gate.py", "seat_token.py"):
        (gate / name).write_text((GATE / name).read_text(), encoding="utf-8")
    body_file = tmp_path / "verdict.md"
    body_file.write_text(body, encoding="utf-8")

    if argv is None:
        argv = ["7", "--body-file", str(body_file)]
        if event is not None:
            argv += ["--event", event]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO": "owner/repo",
        "GH_TOKEN": "token",
        "GH_LOG": str(tmp_path / "gh.log"),
        "GH_POSTED": str(tmp_path / "posted.json"),
        "GH_PY_LOG": str(tmp_path / "python.log"),
        "GH_VIEW_COUNT": str(tmp_path / "views.count"),
        "GH_HEAD": HEAD,
        "REAL_PYTHON": sys.executable,
    }
    if no_head:
        env["GH_NO_HEAD"] = "1"
    if post_fail:
        env["GH_POST_FAIL"] = "1"
    if head_after is not None:
        env["GH_HEAD_2"] = head_after
    if dry_run:
        env["POST_REVIEW_DRY_RUN"] = "1"
    import subprocess

    result = subprocess.run(
        ["bash", str(checkout / "scripts" / "post-review.sh"), *argv],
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
    assert "check-verdict" not in py_log, py_log  # the checker stays out of the POST path
    assert len(_posts(log)) == 1
    assert f"review 4242 at {HEAD}" in result.stdout
    posted = (tmp_path / "posted.json").read_text()
    assert '"event":"APPROVE"' in posted


def test_the_review_is_posted_at_the_head_that_was_read(tmp_path) -> None:
    result, log, _ = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    # Read at the top, and re-read immediately before the POST (#679).
    assert len([line for line in log.splitlines() if line.startswith("pr view")]) == 2


def test_the_post_payload_pins_commit_id_to_the_verified_head(tmp_path) -> None:
    """The body check is not the binding: the POST itself names the commit (#679)."""

    result, _, _ = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    posted = json.loads((tmp_path / "posted.json").read_text())
    assert posted["commit_id"] == HEAD
    assert posted["event"] == "APPROVE"
    assert f"Verdict: PASS at {HEAD}" in posted["body"]


def test_a_head_that_moves_before_the_post_is_refused(tmp_path) -> None:
    """Re-read before the POST: a push in the window must not get a review."""

    moved = "b" * 40
    result, log, _ = _run(tmp_path, head_after=moved)

    assert result.returncode != 0
    assert _posts(log) == []
    assert "moved from" in result.stderr
    assert HEAD in result.stderr
    assert moved in result.stderr
    assert "review 4242" not in result.stdout


def test_an_unreadable_head_is_refused_before_the_post(tmp_path) -> None:
    result, log, _ = _run(tmp_path, no_head=True)

    assert result.returncode != 0
    assert _posts(log) == []
    assert "no headRefOid" in result.stderr


def test_a_body_that_names_another_head_is_refused(tmp_path) -> None:
    """The POST is bound to the live head by the body itself, not by a checker."""

    result, log, py_log = _run(tmp_path, body=f"Verdict: PASS at {'b' * 40}\n")

    assert result.returncode != 0
    assert "check-verdict" not in py_log, py_log
    assert _posts(log) == []
    assert "does not name" in result.stderr
    assert HEAD in result.stderr


def test_a_failed_post_is_nonzero(tmp_path) -> None:
    result, log, _ = _run(tmp_path, post_fail=True)

    assert result.returncode != 0
    assert len(_posts(log)) == 1
    assert "no review posted" in result.stderr
    assert "review 4242" not in result.stdout  # no quotable line without a review


def test_an_empty_body_is_refused_before_any_gh_call(tmp_path) -> None:
    result, log, _ = _run(tmp_path, body="")

    assert result.returncode == 2
    assert log == ""
    assert "missing or empty" in result.stderr


def test_a_fenced_only_head_is_refused(tmp_path) -> None:
    """The gate strips fences, so a head quoted as an example binds nothing."""

    body = f"Verdict: PASS\n\n```text\ngated head {HEAD}\n```\n"
    result, log, _ = _run(tmp_path, body=body)

    assert result.returncode == 1, result.stderr
    assert _posts(log) == []
    assert "adjacent to the verdict" in result.stderr
    assert HEAD in result.stderr


def test_a_quoted_head_is_refused(tmp_path) -> None:
    """``>`` lines are stripped on both sides: a quote is not the verdict's own."""

    result, log, _ = _run(tmp_path, body=f"Verdict: PASS\n\n> gated head {HEAD}\n")

    assert result.returncode == 1, result.stderr
    assert _posts(log) == []
    assert "adjacent to the verdict" in result.stderr


def test_dry_run_reports_the_head_without_posting(tmp_path) -> None:
    result, log, _ = _run(tmp_path, dry_run=True)

    assert result.returncode == 0, result.stderr
    assert _posts(log) == []
    assert f"would post review at {HEAD}" in result.stdout
    assert "review 4242" not in result.stdout


def test_usage_errors_still_exit_two(tmp_path) -> None:
    for name, kwargs in {
        "no-args": {"argv": []},
        "no-body-flag": {"argv": ["7"]},
        "bad-event": {"event": "LGTM"},
    }.items():
        case = tmp_path / name
        case.mkdir()
        result, log, _ = _run(case, **kwargs)

        assert result.returncode == 2, (name, result.stderr)
        assert log == "", (name, log)


def test_the_wrapper_and_the_gate_accept_exactly_the_same_bodies(tmp_path) -> None:
    """AC5: one accept set, so the two rules cannot drift apart again (#669)."""

    import importlib.util

    spec = importlib.util.spec_from_file_location("review_gate", GATE / "review_gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)

    for name, body in PARITY_BODIES.items():
        case = tmp_path / name
        case.mkdir()
        result, log, _ = _run(case, body=body)
        accepted = result.returncode == 0 and len(_posts(log)) == 1

        assert accepted == (gate.bound_verdict(body, HEAD) is not None), (name, result.stderr)
