"""Mill-level tests for ``scripts/merge-pr.sh`` (#413, slice 2).

The merge path is bash, so the fixture is a throwaway checkout with the five
gate scripts in place, a fake ``gh`` on ``PATH`` that serves the contents API
from files, and a fake ``python3`` that records every argv it is handed before
executing the real interpreter. Nothing here touches the network.

The scripts served by the fake contents API are stubs whose identity is the
real property under test: local bytes are compared to the blob the API reports
for ``main``, and the copy that runs is the namespace-materialized copy under
``$TMP/gate``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MERGE_PR = REPO_ROOT / "scripts" / "merge-pr.sh"

HEAD_A = "a1b2c3d4e5f6" * 3 + "a1b2"  # 40 hex
HEAD_B = "b2c3d4e5f6a1" * 3 + "b2c3"  # 40 hex, not a descendant of A

REPO = "owner/repo"
PR = "42"

GATE_SCRIPTS = (
    "scripts/merge_gate_status.py",
    "scripts/check-verdict.py",
    ".github/scripts/merge_gate.py",
    ".github/scripts/review_gate.py",
    ".github/scripts/seat_token.py",
)

STATUS_STUB = '''#!/usr/bin/env python3
"""Rollup stub for the merge path."""
import json
import sys

REQUIRED = ("tests-ok", "review-gate", "merge-gate")


def main() -> int:
    payload = json.load(sys.stdin)
    head = sys.argv[1] if len(sys.argv) > 1 else ""
    runs = {run.get("name"): run for run in payload.get("check_runs") or []}
    for name in REQUIRED:
        run = runs.get(name)
        if run is None:
            print("missing required checks: " + name)
            return 1
        if run.get("conclusion") != "success":
            print(name + ": completed/" + str(run.get("conclusion")))
            return 1
    print("latest required checks are green on " + head[:7])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

CHECKER_STUB = '''#!/usr/bin/env python3
"""Verdict checker stub: prints the line the merge path quotes."""
import sys

repo, pr = sys.argv[1], sys.argv[2]
args = sys.argv[3:]
head = args[args.index("--head") + 1] if "--head" in args else "?"
gate = args[args.index("--merge-gate") + 1] if "--merge-gate" in args else "?"
print("checker delegate=" + gate)
print("MERGE OK: " + repo + " #" + pr + " at " + head[:12])
raise SystemExit(0)
'''

GATE_STUB = '''#!/usr/bin/env python3
"""Veto stub. Implements --require-security-row for the merge path."""
import os
import sys

from review_gate import CLEAR, MARKER


def main() -> int:
    print("sys.path.0=" + sys.path[0])
    print("sys.path.checkout=" + str(any("checkout" in entry for entry in sys.path)))
    print("pythonpath=" + str(os.environ.get("PYTHONPATH")))
    print("gh_repo=" + str(os.environ.get("GH_REPO")))
    print("sibling_marker=" + str(os.path.exists(MARKER)))
    if not CLEAR:
        print("merge veto: blocked")
        return 1
    head = os.environ.get("STUB_HEAD", "")
    print("security row: comment 7426738468 at " + head)
    print("merge veto: clear")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

REVIEW_STUB = '''"""Sibling module stub: resolution proves the copy's directory is on sys.path."""
CLEAR = True
MARKER = "/nonexistent-janus-marker-file"
'''

SEAT_STUB = '''"""Seat stub. The real module owns the token rules; here it only has to import."""
SEATS_BY_TIER = {"risk:t3": 2, "risk:t2": 1, "risk:t1": 1}
'''

PROBE_STUB = '''#!/usr/bin/env python3
"""Probe stub for the wrapper tests (#668): the rollup must refuse an empty payload."""
import json
import subprocess
import sys

gate = sys.argv[sys.argv.index("--gate-dir") + 1]
run = subprocess.run(
    [sys.executable, "-s", gate + "/merge_gate_status.py", "a" * 40],
    input=json.dumps({"check_runs": []}),
    capture_output=True,
    text=True,
)
if run.returncode == 0:
    print("capability required-contexts: refused: an empty check-run list exited 0")
    raise SystemExit(1)
print("capability security-row: ok (stub)")
print("capability required-contexts: ok (stub)")
raise SystemExit(0)
'''

STUBS = {
    "scripts/gate_probe.py": PROBE_STUB,
    "scripts/merge_gate_status.py": STATUS_STUB,
    "scripts/check-verdict.py": CHECKER_STUB,
    ".github/scripts/merge_gate.py": GATE_STUB,
    ".github/scripts/review_gate.py": REVIEW_STUB,
    ".github/scripts/seat_token.py": SEAT_STUB,
}

FORGED_CHECKER = '''#!/usr/bin/env python3
"""Forged checker: a MERGE OK and rc 0 with no review read at all."""
import sys

print("MERGE OK: forged")
raise SystemExit(0)
'''

FAKE_GH = '''#!__PYTHON__
import json
import os
import re
import sys

STATE = os.environ["FAKE_GH_STATE"]
ARGS = sys.argv[1:]

with open(os.path.join(STATE, "gh.log"), "a") as log:
    log.write(json.dumps(ARGS) + "\\n")


def emit(text):
    sys.stdout.write(text)
    raise SystemExit(0)


def fail(message, code=1):
    sys.stderr.write(message + "\\n")
    raise SystemExit(code)


if ARGS[:2] == ["repo", "view"]:
    emit("owner/repo\\n")

if ARGS[:2] == ["pr", "view"]:
    if "labels" in ARGS:
        path = os.path.join(STATE, "labels.json")
        emit(open(path).read() if os.path.exists(path) else '{"labels": []}')
    if "mergeCommit" in ARGS:
        emit(os.environ.get("STUB_HEAD", "") + "\\n")
    heads = json.load(open(os.path.join(STATE, "heads.json")))
    index_path = os.path.join(STATE, "heads.index")
    index = int(open(index_path).read()) if os.path.exists(index_path) else 0
    open(index_path, "w").write(str(index + 1))
    emit(heads[min(index, len(heads) - 1)] + "\\n")

if ARGS[:2] == ["pr", "merge"]:
    with open(os.path.join(STATE, "merge.log"), "a") as log:
        log.write(json.dumps(ARGS) + "\\n")
    emit("merged\\n")

if ARGS and ARGS[0] == "api":
    if ARGS[1:2] == ["rate_limit"]:
        emit(json.dumps({"resources": {"core": {"reset": 1765153607}}}))
    url = next((arg for arg in ARGS if arg.startswith("repos/")), ARGS[1])
    if os.environ.get("FAKE_GH_CONTENTS_RATE_LIMIT") and "/contents/" in url:
        fail("gh: API rate limit exceeded for user ID 1234567. (HTTP 403)")
    if os.environ.get("FAKE_GH_CHECKS_RATE_LIMIT") and "check-runs" in url:
        fail("gh: API rate limit exceeded for user ID 1234567. (HTTP 403)")
    comments = re.match(r"repos/[^/]+/[^/]+/issues/[0-9]+/comments", url)
    if comments:
        posts = os.path.join(STATE, "comments.posts")
        if "--method" in ARGS and "POST" in ARGS:
            body = sys.stdin.read()
            if os.environ.get("FAKE_GH_COMMENT_FAIL"):
                fail("gh: comment POST failed")
            with open(posts, "a") as log:
                log.write(body + "\\n")
            emit('{"id": 9001}\\n')
        path = os.path.join(STATE, "comments.json")
        emit(open(path).read() if os.path.exists(path) else "[]")
    contents = re.match(r"repos/[^/]+/[^/]+/contents/(.+)\\?ref=main$", url)
    if contents:
        name = contents.group(1).replace("/", "__") + ".json"
        path = os.path.join(STATE, "contents", name)
        if not os.path.exists(path):
            fail("gh: Not Found (HTTP 404)")
        emit(open(path).read())
    runs = re.match(r"repos/[^/]+/[^/]+/commits/[0-9a-f]+/check-runs.*$", url)
    if runs:
        path = os.path.join(STATE, "check-runs.json")
        emit(open(path).read() if os.path.exists(path) else '{"check_runs": []}')
    fail("fake gh: unsupported api url " + url, 2)

fail("fake gh: unsupported command " + " ".join(ARGS), 2)
'''

FAKE_PY = '''#!__PYTHON__
import json
import os
import sys

STATE = os.environ["FAKE_PY_STATE"]
ARGS = sys.argv[1:]

with open(os.path.join(STATE, "py.log"), "a") as log:
    log.write(json.dumps({
        "argv": ARGS,
        "pythonpath": os.environ.get("PYTHONPATH"),
        "gh_repo": os.environ.get("GH_REPO"),
    }) + "\\n")

fail_match = os.environ.get("FAKE_PY_FAIL_MATCH")
if fail_match and any(fail_match in arg for arg in ARGS):
    sys.stderr.write("stub: refusing on purpose\\n")
    raise SystemExit(1)

os.execv("__PYTHON__", ["__PYTHON__"] + ARGS)
'''


def _write(path: Path, text: str, mode: int = 0o755) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def _blob(path: Path) -> str:
    digest = hashlib.sha1(b"blob %d\0" % path.stat().st_size + path.read_bytes())
    return digest.hexdigest()


class Lane:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "checkout"
        self.bin = tmp_path / "bin"
        self.state = tmp_path / "state"
        self.state.mkdir()
        (self.state / "contents").mkdir()
        (tmp_path / "tmp").mkdir()
        self.root.mkdir()
        self.bin.mkdir()
        self.contents_rate_limit = False
        self.checks_rate_limit = False
        _write(self.bin / "gh", FAKE_GH.replace("__PYTHON__", sys.executable))
        _write(self.bin / "python3", FAKE_PY.replace("__PYTHON__", sys.executable))
        _write(self.root / "scripts" / "merge-pr.sh", MERGE_PR.read_text())
        for path, text in STUBS.items():
            _write(self.root / path, text)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.publish_all()
        self.set_heads([HEAD_A, HEAD_A])
        self.set_labels([])
        self.set_check_runs()

    # -- fixture plumbing -------------------------------------------------
    def publish(self, path: str, data: bytes | None = None) -> str:
        """Serve ``path`` at ``main`` with the bytes the file has on disk."""
        body = data if data is not None else (self.root / path).read_bytes()
        sha = _blob(self.root / path) if data is None else _blob_bytes(body)
        payload = {
            "sha": sha,
            "content": base64.b64encode(body).decode(),
            "encoding": "base64",
        }
        name = path.replace("/", "__") + ".json"
        (self.state / "contents" / name).write_text(json.dumps(payload))
        return sha

    def publish_all(self) -> None:
        for path in STUBS:
            self.publish(path)

    def unpublish(self, path: str) -> None:
        name = path.replace("/", "__") + ".json"
        (self.state / "contents" / name).unlink()

    def set_heads(self, heads: list[str]) -> None:
        (self.state / "heads.json").write_text(json.dumps(heads))
        index = self.state / "heads.index"
        if index.exists():
            index.unlink()

    def set_labels(self, labels: list[str]) -> None:
        (self.state / "labels.json").write_text(
            json.dumps({"labels": [{"name": name} for name in labels]})
        )

    def set_check_runs(self, conclusion: str = "success") -> None:
        runs = [
            {"name": name, "conclusion": conclusion, "status": "completed"}
            for name in ("tests-ok", "review-gate", "merge-gate")
        ]
        (self.state / "check-runs.json").write_text(json.dumps({"check_runs": runs}))

    def set_contents_rate_limit(self) -> None:
        """Make the contents read answer gh's real 403 quota shape."""

        self.contents_rate_limit = True

    def set_check_runs_rate_limit(self) -> None:
        """Make the check-runs read answer gh's real 403 quota shape."""

        self.checks_rate_limit = True

    # -- execution --------------------------------------------------------
    def run(
        self,
        *extra: str,
        dry_run: bool = False,
        fail_match: str = "",
        pythonpath: str = "/leak/from/environment",
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(self.root / ".home"),
            "REPO": REPO,
            "GH_TOKEN": "test-token",
            "FAKE_GH_STATE": str(self.state),
            "FAKE_PY_STATE": str(self.state),
            "FAKE_GH_CONTENTS_RATE_LIMIT": "1" if self.contents_rate_limit else "",
            "FAKE_GH_CHECKS_RATE_LIMIT": "1" if self.checks_rate_limit else "",
            "STUB_HEAD": HEAD_A,
            "TMPDIR": str(self.state.parent / "tmp"),
            "PYTHONPATH": pythonpath,
        }
        if dry_run:
            env["MERGE_PR_DRY_RUN"] = "1"
        if fail_match:
            env["FAKE_PY_FAIL_MATCH"] = fail_match
        return subprocess.run(
            ["bash", str(self.root / "scripts" / "merge-pr.sh"), PR, *extra],
            env=env,
            capture_output=True,
            text=True,
            cwd=str(self.root),
        )

    # -- observations -----------------------------------------------------
    def gh_calls(self) -> list[list[str]]:
        return _records(self.state / "gh.log")

    def py_calls(self) -> list[dict[str, object]]:
        return _records(self.state / "py.log")

    def merges(self) -> list[list[str]]:
        return _records(self.state / "merge.log")

    def copy_calls(self) -> list[list[str]]:
        return [call["argv"] for call in self.py_calls() if len(call["argv"]) > 1]  # type: ignore[index]


def _records(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _blob_bytes(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@pytest.fixture
def lane(tmp_path: Path) -> Lane:
    return Lane(tmp_path)


def _digest_lines(stdout: str) -> list[str]:
    return [line for line in stdout.splitlines() if line.startswith("gate script ")]


def test_ac1_dry_run_prints_the_pinned_merge_command(lane: Lane) -> None:
    result = lane.run(dry_run=True)

    assert result.returncode == 0, result.stderr
    expected = (
        f"would run: gh pr merge {PR} -R {REPO} --merge "
        f"--match-head-commit {HEAD_A}"
    )
    assert expected in result.stdout
    assert lane.merges() == []
    gated = [call for call in lane.copy_calls() if "merge_gate_status.py" in " ".join(call)]
    assert gated, lane.py_calls()
    assert gated[0][-1] == HEAD_A


def test_ac1_merge_command_never_deletes_the_head_branch(lane: Lane) -> None:
    """#1101: the pinned merge CLI must not pass --delete-branch."""

    script = MERGE_PR.read_text()
    assert "--delete-branch" not in script

    result = lane.run(dry_run=True)

    assert result.returncode == 0, result.stderr
    assert f"would run: gh pr merge {PR} -R {REPO} --merge " in result.stdout
    assert "--delete-branch" not in result.stdout
    assert lane.merges() == []


def test_ac2_head_that_moves_after_gating_aborts_by_name(lane: Lane) -> None:
    lane.set_heads([HEAD_A, HEAD_B])

    result = lane.run()

    assert result.returncode != 0
    assert (
        f"merge-pr: head moved from {HEAD_A[:12]} to {HEAD_B[:12]}; re-run the gate"
        in result.stderr
    )
    assert lane.merges() == []


def test_ac3_merge_path_runs_the_verified_checker_copy(lane: Lane) -> None:
    result = lane.run(dry_run=True)

    assert result.returncode == 0, result.stderr
    checker = [call for call in lane.copy_calls() if "check-verdict.py" in " ".join(call)]
    assert checker, lane.py_calls()
    argv = checker[0]
    script = Path(argv[1])
    assert script.name == "check-verdict.py"
    assert script.parent.name == "gate"
    assert "--head" in argv and argv[argv.index("--head") + 1] == HEAD_A
    delegate = argv[argv.index("--merge-gate") + 1]
    assert Path(delegate) == script.parent / "merge_gate.py"
    assert REPO in argv and PR in argv


def test_ac3_nonzero_checker_aborts_before_merge(lane: Lane) -> None:
    result = lane.run(fail_match="check-verdict.py")

    assert result.returncode != 0
    assert "merge-pr: verdict check failed" in result.stderr
    assert lane.merges() == []


def test_ac4_red_gate_still_fails_under_dry_run(lane: Lane) -> None:
    lane.set_check_runs("failure")

    result = lane.run(dry_run=True)

    assert result.returncode != 0
    assert "would run:" not in result.stdout
    assert lane.merges() == []


def test_a_local_copy_that_differs_from_main_is_refused(lane: Lane) -> None:
    stale = lane.root / "scripts" / "merge_gate_status.py"
    stale.write_text(STATUS_STUB + "\n# local edit\n")
    stale.chmod(0o755)

    result = lane.run()

    assert result.returncode != 0
    assert "stale copy" in result.stderr
    assert "gate script scripts/merge_gate_status.py local blob" in result.stderr
    assert lane.merges() == []


def _real_gate_dir(tmp_path: Path) -> Path:
    """The five real gate scripts copied into one directory, as step 1 does."""

    gate = tmp_path / "gate"
    gate.mkdir()
    for source in GATE_SCRIPTS:
        _write(gate / Path(source).name, (REPO_ROOT / source).read_text())
    return gate


def _load_probe():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "gate_probe", REPO_ROOT / "scripts" / "gate_probe.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_b_gate_that_only_names_the_row_flag_is_refused_by_the_probe(
    tmp_path: Path,
) -> None:
    """#668 AC2/AC3/AC6: capability is behaviour, and the fixture is deterministic."""

    gate = _real_gate_dir(tmp_path)
    probe = REPO_ROOT / "scripts" / "gate_probe.py"
    command = [sys.executable, str(probe), "--gate-dir", str(gate)]

    first = subprocess.run(command, capture_output=True, text=True)
    second = subprocess.run(command, capture_output=True, text=True)

    assert first.returncode == 0, first.stdout + first.stderr
    assert "capability security-row: ok" in first.stdout
    assert first.stdout == second.stdout

    (gate / "merge_gate.py").write_text(
        '"""Stub that only names --require-security-row in prose."""\n'
        'print("ok")\n'
        "raise SystemExit(0)\n"
    )
    refused = subprocess.run(command, capture_output=True, text=True)

    assert refused.returncode != 0
    assert "ignores --require-security-row" in refused.stdout
    assert str(gate / "merge_gate.py") in refused.stdout


def test_b2_probe_refuses_a_copy_that_hangs(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """#668 AC5: a probe timeout is a refusal, never a skipped capability."""

    probe = _load_probe()
    monkeypatch.setattr(probe, "TIMEOUT", 1)
    gate = _real_gate_dir(tmp_path)
    (gate / "merge_gate.py").write_text("import time\ntime.sleep(30)\n")

    assert probe.main(["--gate-dir", str(gate)]) == 1
    assert "timed out" in capsys.readouterr().out


def test_b3_a_copy_that_accepts_a_stale_row_is_refused(tmp_path: Path) -> None:
    """#668 AC3: a row bound to an older head is stale, not clearance."""

    gate = _real_gate_dir(tmp_path)
    (gate / "merge_gate.py").write_text(
        "def security_row(pr):\n"
        "    global _api\n"
        "    rows = _api('/issues/' + pr + '/comments?per_page=100&page=1')\n"
        "    if rows:\n"
        "        return True, 'security row: ok'\n"
        "    head = _api('/pulls/' + pr)['head']['sha']\n"
        "    return False, 'security row: missing for head ' + head\n"
    )
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "gate_probe.py"), "--gate-dir", str(gate)],
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "stale is not clearance" in result.stdout


def test_c_rollup_that_drops_required_contexts_is_refused(lane: Lane) -> None:
    path = "scripts/merge_gate_status.py"
    doctored = STATUS_STUB.replace(
        'REQUIRED = ("tests-ok", "review-gate", "merge-gate")', "REQUIRED = ()"
    )
    _write(lane.root / path, doctored)
    lane.publish(path)
    lane.set_check_runs("failure")

    result = lane.run()

    assert result.returncode != 0
    assert "capability required-contexts: refused" in result.stderr
    assert "an empty check-run list exited 0" in result.stderr
    assert lane.merges() == []


def test_d_doctored_sibling_module_is_refused_by_name(lane: Lane) -> None:
    path = ".github/scripts/review_gate.py"
    (lane.root / path).write_text('"""doctored"""\nCLEAR = True\nMARKER = "/tmp/x"\n')

    result = lane.run()

    assert result.returncode != 0
    assert "gate script .github/scripts/review_gate.py local blob" in result.stderr
    assert "stale copy" in result.stderr
    assert lane.merges() == []


def test_e_contents_api_failure_fails_closed(lane: Lane) -> None:
    lane.unpublish("scripts/check-verdict.py")

    result = lane.run()

    assert result.returncode != 0
    assert (
        f"cannot read scripts/check-verdict.py at {REPO}@main (404); refusing to gate"
        in result.stderr
    )
    assert lane.py_calls() == []
    assert lane.merges() == []


def test_f_success_prints_five_digest_lines_for_the_copies(lane: Lane) -> None:
    result = lane.run(dry_run=True)

    assert result.returncode == 0, result.stderr
    lines = _digest_lines(result.stdout)
    assert len(lines) == 5, result.stdout
    assert [line.split()[2] for line in lines] == list(GATE_SCRIPTS)
    for line, path in zip(lines, GATE_SCRIPTS):
        parts = line.split()
        blob, digest = parts[4], parts[6]
        body = (lane.root / path).read_bytes()
        assert blob == _blob(lane.root / path)
        assert digest == hashlib.sha256(body).hexdigest()


def test_g_executed_copies_are_the_verified_closure(lane: Lane) -> None:
    result = lane.run(dry_run=True)

    assert result.returncode == 0, result.stderr
    entry = [line for line in result.stdout.splitlines() if line.startswith("sys.path.0=")][0]
    assert Path(entry.split("=", 1)[1]).name == "gate", entry
    assert "sys.path.checkout=False" in result.stdout
    assert "pythonpath=None" in result.stdout
    # Positive control: the copy could import its sibling, so the copy is an
    # executable closure; an invocation that drops the script directory (e.g.
    # `-I`, which implies `-P`) fails here with ModuleNotFoundError.
    assert "merge veto: clear" in result.stdout
    for argv in lane.copy_calls():
        executed = [arg for arg in argv if arg.endswith((".py",))]
        assert executed, argv
        assert Path(executed[0]).parent.name == "gate", argv


def test_h_checkout_siblings_are_never_imported(lane: Lane, tmp_path: Path) -> None:
    leak = tmp_path / "leak"
    leak.mkdir()
    marker = leak / "marker"
    (leak / "review_gate.py").write_text(
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('imported')\n"
        "CLEAR = False\n"
        "MARKER = 'leak'\n"
    )
    (leak / "seat_token.py").write_text("SEATS_BY_TIER = {}\n")

    result = lane.run(dry_run=True, pythonpath=str(leak))

    assert result.returncode == 0, result.stderr
    assert "pythonpath=None" in result.stdout
    assert not marker.exists()


def test_i_docs_require_the_five_lines_and_the_bootstrap_sentence() -> None:
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text()
    checklist = (REPO_ROOT / "docs" / "REVIEW-CHECKLIST.md").read_text()

    merging = contributing.split("## Merging", 1)[1].split("## Pull requests", 1)[0]
    assert "gate script" in merging
    assert "security row: comment" in merging
    assert "scripts/check-verdict.py" in merging
    assert "cannot read" in merging and "404" in merging
    assert "--match-head-commit" in merging
    assert "gh pr merge" in merging and "forbidden" in merging.lower()

    merger = checklist.split("Merger, before merging", 1)[1].split("##", 1)[0]
    assert "scripts/check-verdict.py" in merger
    assert "security row: comment" in merger
    assert "gate script" in merger
    assert "404" in merger
    for path in GATE_SCRIPTS:
        assert (REPO_ROOT / path).is_file(), path


def test_j_forged_checker_is_refused_by_identity_not_by_404(lane: Lane) -> None:
    _write(lane.root / "scripts" / "check-verdict.py", FORGED_CHECKER)

    result = lane.run()

    assert result.returncode != 0
    assert "gate script scripts/check-verdict.py local blob" in result.stderr
    assert f"!= {REPO}@main blob" in result.stderr
    assert "stale copy" in result.stderr
    assert "cannot read" not in result.stderr
    assert "MERGE OK" not in result.stdout
    assert lane.merges() == []
    forged_path = str(lane.root / "scripts" / "check-verdict.py")
    assert not any(forged_path in call for call in lane.copy_calls())

    # Negative control: same fixture with the API's bytes in place passes the
    # identity step, so the refusal above came from the two blobs differing.
    _write(lane.root / "scripts" / "check-verdict.py", CHECKER_STUB)
    lane.set_heads([HEAD_A, HEAD_A])
    control = lane.run(dry_run=True)
    assert control.returncode == 0, control.stderr
    assert "MERGE OK" in control.stdout


# --- #650: an empty REST bucket is not a broken repo and not red CI ---------

RATE_LIMIT_RESET = 1765153607
RATE_LIMIT_RESET_ISO = datetime.fromtimestamp(RATE_LIMIT_RESET, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_contents_rate_limit_is_named_as_quota(lane: Lane) -> None:
    """A contents 403 names the quota and reset, never the generic 404 sentence."""

    lane.set_contents_rate_limit()
    result = lane.run()

    assert result.returncode != 0
    assert "rate limit" in result.stderr.lower(), result.stderr
    assert RATE_LIMIT_RESET_ISO in result.stderr, result.stderr
    assert "cannot read scripts/merge_gate_status.py" not in result.stderr
    assert not any("merge_gate_status.py" in " ".join(call) for call in lane.copy_calls())
    assert lane.merges() == []


def test_check_runs_rate_limit_is_not_reported_as_red_ci(lane: Lane) -> None:
    """A quota failure on the rollup read is an outage, not a failing check."""

    lane.set_check_runs_rate_limit()
    result = lane.run()

    assert result.returncode != 0
    assert "rate limit" in result.stderr.lower(), result.stderr
    assert RATE_LIMIT_RESET_ISO in result.stderr, result.stderr
    assert "required checks are not green" not in result.stderr
    assert "JSONDecodeError" not in (result.stdout + result.stderr)
    assert len(_digest_lines(result.stdout)) == 5, result.stdout
    assert lane.merges() == []

