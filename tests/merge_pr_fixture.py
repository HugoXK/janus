"""Shared fixture for the ``scripts/merge-pr.sh`` wrapper tests (#413).

The merge path is bash and now verifies five gate scripts against ``main``
before it runs them, so a wrapper test needs all five files in a throwaway
checkout plus a ``gh`` that can serve the contents API. This module builds that
checkout, a fake ``gh`` that reads the contents it is asked for out of the same
checkout (so identity passes unless the test edits a file), and a fake
``python3`` that can fail on a chosen argv pattern or hand over to the real
interpreter.

Nothing here touches the network.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

# Real commits, so the merge path's ancestry check (#641) has objects to walk:
# `HEAD` is an empty-tree commit the gated head can be bound to, and the orphan
# is an unrelated commit that exists but does not descend from it.
HEAD = "03f38b2e92a7d2d56daec443dd103f3fe38d8ff5"
ORPHAN_HEAD = "f0ca9ccc8097951a6ec0f3bf41602d2669f0b72b"
OTHER_HEAD = "b" * 40

GATE_PATHS = (
    "scripts/merge_gate_status.py",
    "scripts/check-verdict.py",
    ".github/scripts/merge_gate.py",
    ".github/scripts/review_gate.py",
    ".github/scripts/seat_token.py",
)

GATE_STUB = (
    "#!/usr/bin/env python3\n"
    '"""Veto stub: implements --require-security-row for the merge path."""\n'
    "import os\n"
    "import sys\n"
    "\n"
    "from review_gate import CLEAR\n"
    "\n"
    "\n"
    "def main() -> int:\n"
    "    if not CLEAR:\n"
    '        print("merge veto: blocked")\n'
    "        return 1\n"
    "    head = os.environ.get('STUB_HEAD', '')\n"
    "    row = os.environ.get('STUB_SECURITY_ROW')\n"
    "    if row:\n"
    "        print(row)\n"
    "    else:\n"
    "        print('security row: comment 7426738468 at ' + head)\n"
    '    print("merge veto: clear")\n'
    "    return 0\n"
    "\n"
    "\n"
    'if __name__ == "__main__":\n'
    "    raise SystemExit(main())\n"
)

# The probe is a stub here for the same reason the gate scripts are: this
# fixture tests the wrapper, not the probe (#668). It still behaves like the
# real one where the wrapper can see it, so the doctored-rollup case stays a
# behavioural refusal rather than a string match.
PROBE_STUB = (
    "#!/usr/bin/env python3\n"
    '"""Probe stub: refuses a rollup that accepts an empty payload."""\n'
    "import json\n"
    "import subprocess\n"
    "import sys\n"
    "\n"
    'gate = sys.argv[sys.argv.index("--gate-dir") + 1]\n'
    "run = subprocess.run(\n"
    '    [sys.executable, "-s", gate + "/merge_gate_status.py", "a" * 40],\n'
    '    input=json.dumps({"check_runs": []}),\n'
    "    capture_output=True,\n"
    "    text=True,\n"
    ")\n"
    "if run.returncode == 0:\n"
    '    print("capability required-contexts: refused: an empty check-run list exited 0")\n'
    "    raise SystemExit(1)\n"
    'print("capability security-row: ok (stub)")\n'
    'print("capability required-contexts: ok (stub)")\n'
    "raise SystemExit(0)\n"
)

CHECKER_STUB = (
    "#!/usr/bin/env python3\n"
    '"""Verdict stub: prints the line the merge path quotes."""\n'
    "import sys\n"
    "\n"
    "repo, pr = sys.argv[1], sys.argv[2]\n"
    "head = sys.argv[sys.argv.index('--head') + 1]\n"
    "print('MERGE OK: ' + repo + ' #' + pr + ' at ' + head[:12])\n"
    "raise SystemExit(0)\n"
)

REVIEW_STUB = '"""Sibling stub: resolves only when the copy keeps its directory."""\nCLEAR = True\n'
SEAT_STUB = '"""Seat stub."""\nSEATS_BY_TIER = {"risk:t3": 2, "risk:t2": 1, "risk:t1": 1}\n'


def write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _commit_empty(
    checkout: Path, date: str, message: str, parents: tuple[str, ...] = ()
) -> str:
    """One empty-tree commit with a fixed identity, so its sha never drifts.

    The default merge is the ``gh pr merge --merge`` shape: two parents,
    ``^2 == HEAD`` and ``M != HEAD``. A single-parent commit let both F1 and F3
    in #654 stay hidden.
    """

    ident = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Janus Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_NAME": "Janus Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_DATE": date,
    }
    env = {**os.environ, **ident}
    tree = subprocess.run(
        ["git", "mktree"],
        cwd=checkout,
        input="",
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()
    command = ["git", "commit-tree", tree, "-m", message]
    for parent in parents:
        command.extend(["-p", parent])
    return subprocess.run(
        command,
        cwd=checkout,
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()


def _fake_gh() -> str:
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$GH_LOG"\n'
        'case "$*" in\n'
        '  "pr view "*)\n'
        '    case "$*" in\n'
        '      *"--json labels"*)\n'
        '        if [ -n "${GH_LABELS_FAIL:-}" ]; then\n'
        '          echo "gh: could not read labels for the PR" >&2\n'
        "          exit 1\n"
        "        fi\n"
        '        if [ -n "${GH_LABELS_HOLD:-}" ]; then\n'
        '          count=$(( $(cat "$GH_LABELS_COUNT" 2>/dev/null || echo 0) + 1 ))\n'
        '          printf \'%s\' "$count" >"$GH_LABELS_COUNT"\n'
        '          if [ "$count" -gt "${GH_LABELS_FLIP_AFTER:-0}" ]; then\n'
        '            cat "$GH_LABELS_HOLD"\n'
        "            exit 0\n"
        "          fi\n"
        "        fi\n"
        '        cat "$GH_LABELS" ;;\n'
        '      *"--json state"*)\n'
        # Merge state lives in a file so `pr merge` can flip it to MERGED, the
        # way the real API does before the branch delete fails (#641).
        '        if [ -n "${GH_STATE:-}" ]; then printf \'%s\\n\' "$GH_STATE"\n'
        '        elif [ -f "$GH_STATE_FILE" ]; then cat "$GH_STATE_FILE"\n'
        "        else printf 'OPEN\\n'; fi ;;\n"
        '      *"--json mergeCommit"*)\n'
        '        printf \'%s\\n\' "$GH_MERGE_SHA" ;;\n'
        '      *"--json mergeable"*)\n'
        '        if [ -n "${GH_MERGEABLE_FILE:-}" ]; then\n'
        '          n=$(( $(cat "$GH_MERGEABLE_COUNT" 2>/dev/null || echo 0) + 1 ))\n'
        '          printf \'%s\' "$n" >"$GH_MERGEABLE_COUNT"\n'
        '          total=$(wc -l <"$GH_MERGEABLE_FILE")\n'
        '          if [ "$n" -gt "$total" ]; then n="$total"; fi\n'
        '          sed -n "${n}p" "$GH_MERGEABLE_FILE"\n'
        '        else\n'
        "          printf 'true\\tclean\\n'\n"
        '        fi ;;\n'
        '      *) echo "$GH_HEAD" ;;\n'
        "    esac ;;\n"
        '  api*check-runs*) cat "$GH_CHECKS" ;;\n'
        '  api*"--method POST"*comments*)\n'
        "    cat >\"$GH_POSTED\"\n"
        '    if [ -n "${GH_COMMENT_FAIL:-}" ]; then\n'
        '      echo "gh: comment POST failed" >&2\n'
        "      exit 1\n"
        "    fi\n"
        '    printf \'{"id": 9001}\\n\' ;;\n'
        '  api*"/issues/"*"/comments"*) cat "$GH_COMMENTS" ;;\n'
        '  api*"/pulls/"*"/reviews"*) cat "$GH_REVIEWS" ;;\n'
        '  api*"/statuses"*) cat "$GH_STATUSES" ;;\n'
        '  api*"/commits/"*)\n'
        '    url=""\n'
        '    for arg in "$@"; do\n'
        '      case "$arg" in repos/*/commits/*) url="$arg" ;; esac\n'
        '    done\n'
        '    sha="${url##*/}"\n'
        '    jq -cn --arg sha "$sha" --slurpfile p "$GH_PARENTS" \\\n'
        '      \'{sha: $sha, parents: (($p[0][$sha] // []) | map({sha: .}))}\' ;;\n'
        '  api*"/contents/"*)\n'
        '    url="$2"\n'
        '    path="${url#*/contents/}"\n'
        '    path="${path%?ref=main}"\n'
        '    blob="$(git -C "$GH_CHECKOUT" hash-object -- "$path")"\n'
        '    printf \'{"sha":"%s","content":"%s"}\\n\' "$blob" \\\n'
        '      "$(base64 -w0 "$GH_CHECKOUT/$path")"\n'
        "    ;;\n"
        '  "pr merge "*)\n'
        '    if [ -n "${GH_STATE_MERGED:-}" ] || [ "$(cat "$GH_STATE_FILE" 2>/dev/null)" = "MERGED" ]; then\n'
        '      echo "gh: PR 12 is already merged" >&2\n'
        "      exit 1\n"
        "    fi\n"
        '    if [ -n "${GH_MERGE_EXIT:-}" ]; then\n'
        '      echo "gh: merge failed" >&2\n'
        '      exit "$GH_MERGE_EXIT"\n'
        "    fi\n"
        '    printf \'MERGED\\n\' >"$GH_STATE_FILE"\n'
        '    if [ -n "${GH_MERGE_DELETE_FAIL:-}" ]; then\n'
        '      echo "failed to delete remote branch fixture: HTTP 404: Reference does not exist" >&2\n'
        "      exit 1\n"
        "    fi ;;\n"
        '  *) echo "unexpected gh: $*" >&2; exit 2 ;;\n'
        "esac\n"
    )


def _fake_python() -> str:
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [ -n "${PY_FAIL_MATCH:-}" ]; then\n'
        '  case "$*" in\n'
        '    *"$PY_FAIL_MATCH"*) echo "python3 stub: refusing on purpose" >&2; '
        'exit "${PY_FAIL_RC:-9}" ;;\n'
        "  esac\n"
        "fi\n"
        'exec "$REAL_PYTHON" "$@"\n'
    )


def check_run(
    name: str,
    conclusion: str,
    stamp: str,
    *,
    head: str = HEAD,
) -> dict[str, Any]:
    """One check-run row: the shape `gh api .../check-runs` returns.

    ``head`` is carried because the merge path must bind each run to the head it
    asked about (#557 AC10, case (c)); a success for another head must not count.
    """

    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": stamp,
        "head_sha": head,
    }


def default_check_runs(
    *, conclusion: str = "success", head: str = HEAD
) -> list[dict[str, Any]]:
    return [
        check_run(name, conclusion, f"2026-11-30T0{index}:00:00Z", head=head)
        for index, name in enumerate(
            ("tests-ok", "review-gate", "merge-gate"), start=1
        )
    ]


def _head_commit(checkout: Path, head: str) -> str:
    """The head the script and the fake ``gh`` are bound to.

    The record path refuses a merge commit that does not descend from the gated
    head (#641), so a head has to be a real commit. A wrapper test may name a
    synthetic 40-hex head that exists in no repository; that value still drives
    ``STUB_HEAD`` so the security-row assertion can name it, but the merge path
    is bound to the fixture commit.
    """

    if subprocess.run(
        ["git", "cat-file", "-e", f"{head}^{{commit}}"],
        cwd=checkout,
        capture_output=True,
    ).returncode == 0:
        return head
    return HEAD


def build(
    tmp_path: Path,
    *,
    conclusion: str = "success",
    check_runs: list[dict[str, Any]] | None = None,
    head: str = HEAD,
    historyless: bool = False,
    with_remote: bool = False,
    advisory_allowlist: str | None = None,
    allowlist_missing: bool = False,
) -> tuple[Path, Path, Path, str]:
    """Build the throwaway checkout; return (checkout, bin_dir, log, head)."""

    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / ".github" / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / "scripts" / "merge-pr.sh").write_text(
        (ROOT / "scripts" / "merge-pr.sh").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (checkout / "scripts" / "merge_gate_status.py").write_text(
        (ROOT / "scripts" / "merge_gate_status.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (checkout / "scripts" / "check-verdict.py").write_text(CHECKER_STUB, encoding="utf-8")
    (checkout / "scripts" / "gate_probe.py").write_text(PROBE_STUB, encoding="utf-8")
    (checkout / ".github" / "scripts" / "merge_gate.py").write_text(GATE_STUB, encoding="utf-8")
    (checkout / ".github" / "scripts" / "review_gate.py").write_text(REVIEW_STUB, encoding="utf-8")
    (checkout / ".github" / "scripts" / "seat_token.py").write_text(SEAT_STUB, encoding="utf-8")
    allowlist = checkout / "scripts" / "merge-pr-advisory-checks.txt"
    if allowlist_missing:
        pass
    elif advisory_allowlist is not None:
        allowlist.write_text(advisory_allowlist, encoding="utf-8")
    else:
        allowlist.write_text(
            (ROOT / "scripts" / "merge-pr-advisory-checks.txt").read_text(
                encoding="utf-8"
            ),
            encoding="utf-8",
        )
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    assert (
        _commit_empty(checkout, "2026-01-01T00:00:00+0000", "fixture base") == HEAD
    )
    assert (
        _commit_empty(checkout, "2026-01-02T00:00:00+0000", "fixture orphan")
        == ORPHAN_HEAD
    )
    # A real `gh pr merge --merge` shape: two parents, `^2 == HEAD`, `M != HEAD`.
    merge_base = _commit_empty(checkout, "2026-01-03T00:00:00+0000", "fixture merge base")
    merge_commit = _commit_empty(
        checkout, "2026-01-04T00:00:00+0000", "fixture merge of gated head",
        parents=(merge_base, HEAD),
    )
    (tmp_path / "merge-sha").write_text(merge_commit + "\n", encoding="utf-8")
    (tmp_path / "parents.json").write_text(
        json.dumps({merge_commit: [merge_base, HEAD]}), encoding="utf-8"
    )

    script_head = _head_commit(checkout, head)

    if historyless:
        # #702: tonight's gate tree was seven copied files plus `git init`. With
        # a remote the merge commit is reachable from `refs/heads/merged`.
        bare = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        subprocess.run(
            ["git", "-C", str(checkout), "push", "-q", str(bare),
             f"{merge_commit}:refs/heads/merged"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(bare), "config", "uploadpack.allowAnySHA1InWant", "true"],
            check=True,
        )
        shutil.rmtree(checkout / ".git")
        subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
        if with_remote:
            subprocess.run(["git", "-C", str(checkout), "remote", "add",
                            "origin", str(bare)], check=True)
    checks = tmp_path / "checks.json"
    runs = (
        check_runs
        if check_runs is not None
        else default_check_runs(conclusion=conclusion, head=script_head)
    )
    checks.write_text(json.dumps({"check_runs": runs}), encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    write_executable(bin_dir / "gh", _fake_gh())
    write_executable(bin_dir / "python3", _fake_python())
    return checkout, bin_dir, tmp_path / "gh.log", script_head


def commit_merge(
    checkout: Path, *, first: str = "", second: str = ""
) -> str:
    """Build a deterministic two-parent commit for the identity tests (#654)."""

    parents = tuple(parent for parent in (first, second) if parent)
    return _commit_empty(
        checkout,
        "2026-01-05T00:00:00+0000",
        "fixture merge under test",
        parents=parents,
    )


def default_merge_sha(tmp_path: Path) -> str:
    """The merge commit ``build()`` created for this lane."""

    return (tmp_path / "merge-sha").read_text(encoding="utf-8").strip()


def run(
    tmp_path: Path,
    *,
    fail_match: str = "",
    head: str = HEAD,
    conclusion: str = "success",
    labels: tuple[str, ...] = (),
    labels_fail: bool = False,
    check_runs: list[dict[str, Any]] | None = None,
    extra_env: dict[str, str] | None = None,
    historyless: bool = False,
    with_remote: bool = False,
    args: tuple[str, ...] = (),
    statuses: list[dict[str, Any]] | None = None,
    advisory_allowlist: str | None = None,
    allowlist_missing: bool = False,
) -> tuple[subprocess.CompletedProcess[str], str]:
    checkout, bin_dir, log, script_head = build(
        tmp_path, conclusion=conclusion, check_runs=check_runs, head=head,
        historyless=historyless, with_remote=with_remote,
        advisory_allowlist=advisory_allowlist,
        allowlist_missing=allowlist_missing,
    )
    scratch = tmp_path / "tmp"
    scratch.mkdir(exist_ok=True)
    comments_path = tmp_path / "comments.json"
    if not comments_path.exists():
        comments_path.write_text("[]", encoding="utf-8")
    reviews_path = tmp_path / "reviews.json"
    if not reviews_path.exists():
        reviews_path.write_text(
            json.dumps([{"id": 7001, "state": "APPROVED", "commit_id": HEAD}]),
            encoding="utf-8",
        )
    statuses_path = tmp_path / "statuses.json"
    if statuses is not None:
        statuses_path.write_text(json.dumps(statuses), encoding="utf-8")
    elif not statuses_path.exists():
        statuses_path.write_text(
            json.dumps([{"id": 8001, "context": "chief-merge-authorization"}]),
            encoding="utf-8",
        )
    labels_path = tmp_path / "labels.json"
    labels_path.write_text(
        json.dumps({"labels": [{"name": name} for name in labels]}),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "REPO": "owner/repo",
        "GH_TOKEN": "token",
        "GH_LOG": str(log),
        "GH_HEAD": script_head,
        "GH_LABELS": str(labels_path),
        "GH_LABELS_FAIL": "1" if labels_fail else "",
        "GH_CHECKS": str(tmp_path / "checks.json"),
        "GH_CHECKOUT": str(checkout),
        "TMPDIR": str(scratch),
        "REAL_PYTHON": sys.executable,
        "STUB_HEAD": head,
        "GH_MERGE_SHA": default_merge_sha(tmp_path),
        "GH_COMMENTS": str(tmp_path / "comments.json"),
        "GH_REVIEWS": str(reviews_path),
        "GH_STATUSES": str(statuses_path),
        "GH_PARENTS": str(tmp_path / "parents.json"),
        "GH_MERGEABLE_FILE": "",
        "GH_MERGEABLE_COUNT": str(tmp_path / "mergeable.count"),
        "GH_COMMENT_FAIL": "",
        "GH_POSTED": str(tmp_path / "posted.jsonl"),
        "GH_STATE_FILE": str(tmp_path / "state"),
        "GH_MERGE_EXIT": "",
        "GH_MERGE_DELETE_FAIL": "",
        "PY_FAIL_MATCH": fail_match,
    }
    # The host environment must not turn the dry run on behind a test's back, but
    # a test has to be able to: the pop runs before the overrides (#761).
    env.pop("MERGE_PR_DRY_RUN", None)
    env.update(extra_env or {})
    result = subprocess.run(
        [
            "bash",
            (checkout / "scripts" / "merge-pr.sh").as_posix(),
            "12",
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    log_text = log.read_text(encoding="utf-8") if log.exists() else ""
    return result, log_text
