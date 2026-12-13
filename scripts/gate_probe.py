#!/usr/bin/env python3
"""Probe the copied gate scripts for the capability the merge path needs (#668).

Capability is what a copy *does*, not what its source says. ``merge-pr.sh`` used
to grep the copied bytes for ``--require-security-row`` and for the three context
names, so a file that only mentioned them in prose passed and then gated
nothing. Each capability here is a fixed fixture plus the observed return code
and message, and every fixture is cross-checked against a permissive stub: when
it cannot tell that stub from a working gate, the probe refuses rather than
report a pass it cannot justify.

No network: ``_api`` is replaced on the imported copy and ``GH_TOKEN``,
``GITHUB_TOKEN`` and ``GH_REPO`` are removed from every child environment. The
same gate directory in gives byte-identical stdout out.

Usage: python3 scripts/gate_probe.py --gate-dir <dir holding the copies>
Exit: 0 every capability held, 1 refused, 2 usage.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HEAD = "a" * 40
STALE = "b" * 40
CONTEXTS = ("tests-ok", "review-gate", "merge-gate")
TIMEOUT = 60
CHILD_ENV = {
    key: value
    for key, value in os.environ.items()
    if key not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_REPO", "PYTHONPATH")
}


def _row(comment_id: int, at: str, sha: str) -> dict[str, object]:
    # The live fixture must carry evidence, not just the sentence: a bare row is
    # refused by #876, and a probe that still calls it "live" would refuse every
    # merge for the wrong reason.
    body = (
        f"Security: no blocker at {sha}\n\n"
        "Read the diff at this head: `scripts/gate_probe.py` and "
        "`.github/scripts/merge_gate.py`.\n\n"
        "No new input parsing, SQL, shell, path or URL construction; no secret "
        "material; the head token is matched exactly, never by prefix.\n\n"
        "Ran: `python3 scripts/gate_probe.py --gate-dir <copy>` in this tree.\n"
        "Scope: the delta at this head only; this row binds no verdict or merge "
        "claim of its own.\n"
    )
    return {
        "id": comment_id,
        "user": {"login": "HugoXK"},
        "created_at": at,
        "body": body,
    }


SECURITY_ROWS = {
    "missing": [],
    "stale": [_row(2, "2026-01-02T00:00:00Z", STALE)],
    "live": [_row(3, "2026-01-03T00:00:00Z", HEAD)],
}
GREEN_RUNS = {
    "check_runs": [
        {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "completed_at": f"2026-01-0{index}T00:00:00Z",
            "head_sha": HEAD,
        }
        for index, name in enumerate(CONTEXTS, start=1)
    ]
}
EMPTY_RUNS = {"check_runs": []}

# Imports the *copied* ``merge_gate.py`` and replaces its ``_api``, the seam the
# gate itself calls. A copy without ``security_row`` cannot refuse, so it is
# reported as a pass — the permissive shape the fixture has to expose.
DRIVER = """
import json
import sys

gate_dir, rows_json, head, stale = sys.argv[1:5]
sys.path.insert(0, gate_dir)
import merge_gate as gate

if not hasattr(gate, "security_row"):
    print("capability absent: merge_gate.py has no security_row")
    raise SystemExit(0)


def api(url):
    if "/files?" in url:
        return []
    if "/comments?" in url:
        return json.loads(rows_json) if "page=1" in url else []
    if "/timeline?" in url:
        return []
    if "/pulls/" in url:
        return {
            "head": {"sha": head},
            "labels": [{"name": "risk:T2"}],
            "user": {"login": "author"},
        }
    raise AssertionError("unexpected api path " + url)


gate._api = api
ok, detail = gate.security_row("1")
print(detail)
raise SystemExit(0 if ok else 1)
"""

PROSE_STUB = (
    '"""Only names --require-security-row in prose."""\n'
    'print("ok")\nraise SystemExit(0)\n'
)
STATUS_STUB = (
    '"""Only names the required contexts in prose."""\n'
    'print("tests-ok review-gate merge-gate")\nraise SystemExit(0)\n'
)


class Refusal(Exception):
    """A capability could not be verified, so the merge path must not proceed."""


def _run(argv: list[str], *, cwd: Path, stdin: str = "") -> tuple[int, str]:
    try:
        done = subprocess.run(  # noqa: S603  # fixed argv: python3 + a copy we wrote
            argv,
            cwd=str(cwd),
            env=CHILD_ENV,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise Refusal(f"timed out after {TIMEOUT}s: {' '.join(argv)}") from exc
    except OSError as exc:
        raise Refusal(f"cannot run {' '.join(argv)}: {exc}") from exc
    return done.returncode, (done.stdout + done.stderr).strip()


def _security_row(gate_dir: Path) -> str:
    target = gate_dir / "merge_gate.py"
    seen = {
        name: _run(
            [sys.executable, "-s", "-c", DRIVER, str(gate_dir), json.dumps(rows), HEAD, STALE],
            cwd=gate_dir,
        )
        for name, rows in SECURITY_ROWS.items()
    }
    code, out = seen["missing"]
    if code == 0:
        raise Refusal(
            f"{target} ignores --require-security-row / did not refuse an absent "
            "security row"
        )
    if "security row" not in out or HEAD not in out:
        raise Refusal(f"{target} refused an absent row without naming the head: {out}")
    code, out = seen["stale"]
    if code == 0:
        raise Refusal(f"{target} accepted a row bound to {STALE}: stale is not clearance")
    if STALE not in out or HEAD not in out:
        raise Refusal(f"{target} did not name both heads on a stale row: {out}")
    code, out = seen["live"]
    if code != 0:
        raise Refusal(f"{target} refused a row that names the head: {out}")
    return "merge_gate.py: absent=rc1, stale=rc1, live=rc0"


def _required_contexts(gate_dir: Path) -> str:
    target = gate_dir / "merge_gate_status.py"
    argv = [sys.executable, "-s", str(target), HEAD]
    code, out = _run(argv, cwd=gate_dir, stdin=json.dumps(EMPTY_RUNS))
    if code == 0:
        raise Refusal(f"{target} ignores its payload: an empty check-run list exited 0")
    absent = [name for name in CONTEXTS if name not in out]
    if absent:
        raise Refusal(
            f"{target} refused an empty payload without naming {', '.join(absent)}: {out}"
        )
    code, out = _run(argv, cwd=gate_dir, stdin=json.dumps(GREEN_RUNS))
    if code != 0:
        raise Refusal(f"{target} refused an all-green payload: {out}")
    return "merge_gate_status.py: empty=rc1 naming all three, green=rc0"


def _require_stub_fails(check, stub_name: str, body: str) -> None:
    """A stub that only names a capability must not pass the fixture."""

    with tempfile.TemporaryDirectory(prefix="gate-probe-control-") as tmp:
        (Path(tmp) / stub_name).write_text(body, encoding="utf-8")
        try:
            check(Path(tmp))
        except Refusal:
            return
    raise Refusal(
        f"fixture is not discriminating: a permissive {stub_name} passed, so a "
        "pass would prove nothing"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe copied gate scripts (#668).")
    parser.add_argument("--gate-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    if not args.gate_dir.is_dir():
        parser.error(f"--gate-dir {args.gate_dir} is not a directory")
    failures = 0
    for name, check, stub_name, stub_body in (
        ("security-row", _security_row, "merge_gate.py", PROSE_STUB),
        ("required-contexts", _required_contexts, "merge_gate_status.py", STATUS_STUB),
    ):
        try:
            _require_stub_fails(check, stub_name, stub_body)
            detail = check(args.gate_dir)
        except Refusal as exc:
            failures += 1
            print(f"capability {name}: refused: {exc}")
            continue
        print(f"capability {name}: ok ({detail})")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
