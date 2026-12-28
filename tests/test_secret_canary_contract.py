from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "secret_canary.sh"
TOKEN = re.compile(r"ghp_[0-9a-f]{48}")
GUARD = 'if [ "$#" -gt 1 ]; then\n  echo "usage: $0 [red|green]" >&2\n  exit 2\nfi\n'

SHIM = '''#!/usr/bin/env python3
import io, json, os, pathlib, subprocess, sys, tarfile
out = pathlib.Path(os.environ["FAKE_GITLEAKS_OUT"])
out.mkdir(parents=True, exist_ok=True)
argv = sys.argv[1:]
source = argv[argv.index("--source") + 1] if "--source" in argv else None
record = {"argv": argv, "cwd": os.getcwd(), "source": source, "commits": None, "tree": None}
if source and pathlib.Path(source).is_dir():
    def git(*a):
        return subprocess.run(["git", "-C", source, *a], capture_output=True)
    count = git("rev-list", "--count", "HEAD")
    record["commits"] = int(count.stdout) if count.returncode == 0 else count.returncode
    archive = git("archive", "HEAD")
    tree = {}
    if archive.returncode == 0:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
            for member in tf.getmembers():
                if member.isfile():
                    stream = tf.extractfile(member)
                    tree[member.name] = stream.read().decode("utf-8", "replace") if stream else ""
    record["tree"] = tree
(out / f"call-{len(list(out.glob('call-*.json')))}.json").write_text(json.dumps(record))
sys.exit(int(os.environ.get("FAKE_GITLEAKS_RC", "0")))
'''


def _run(tmp_path, args, rc, script_text=None):
    script = tmp_path / "scripts" / "secret_canary.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(SCRIPT.read_text() if script_text is None else script_text)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "gitleaks"
    shim.write_text(SHIM)
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "record"
    shutil.rmtree(record, ignore_errors=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", TMPDIR=str(scratch),
               FAKE_GITLEAKS_OUT=str(record), FAKE_GITLEAKS_RC=str(rc))
    proc = subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                          env=env, cwd=ROOT)
    calls = [json.loads(p.read_text()) for p in sorted(record.glob("call-*.json"))] if record.exists() else []
    return proc, calls


def _check(tmp_path, args, rc, expect_rc, tree_expect, script_text=None):
    proc, calls = _run(tmp_path, args, rc, script_text)
    problems = []
    if proc.returncode != expect_rc:
        problems.append(f"{args}: rc={proc.returncode}, expected {expect_rc}")
    if len(calls) != 1:
        problems.append(f"{args}: gitleaks invoked {len(calls)} times")
        return problems, None
    rec = calls[0]
    source = rec["source"]
    path = Path(source).resolve() if source else None
    scratch = (tmp_path / "scratch").resolve()
    if path is None or not path.is_relative_to(scratch) or path.is_relative_to(ROOT.resolve()):
        problems.append(f"{args}: scanned tree {source!r} is not in a throwaway tmp dir")
    elif path.exists():
        problems.append(f"{args}: temporary dir {source} was not removed")
        shutil.rmtree(path, ignore_errors=True)
    if rec["commits"] != 1:
        problems.append(f"{args}: throwaway repo has {rec['commits']} commit(s)")
    tree = rec["tree"] or {}
    if set(tree) != {"planted.txt"}:
        problems.append(f"{args}: single commit files = {sorted(tree)}")
    expected = ["detect", "--source", source, "--no-banner", "--redact", "--exit-code", "2"]
    if rec["argv"] != expected:
        problems.append(f"{args}: argv {rec['argv']!r} != {expected!r}")
    tokens = TOKEN.findall("\n".join(tree.values()))
    if tree_expect == "red" and len(tokens) != 1:
        problems.append(f"{args}: planted tree has {len(tokens)} canary tokens")
    if tree_expect == "green" and tokens:
        problems.append(f"{args}: green tree contains a credential-shaped token")
    return problems, (tokens[0] if tokens else None)


def _contract_problems(tmp_path, script_text=None):
    problems = []
    status_cmd = ["git", "-C", str(ROOT), "status", "--porcelain"]
    before = subprocess.run(status_cmd, capture_output=True, text=True).stdout
    first, token1 = _check(tmp_path, ("red",), 2, 0, "red", script_text)
    second, token2 = _check(tmp_path, ("red",), 2, 0, "red", script_text)
    green, _ = _check(tmp_path, ("green",), 0, 0, "green", script_text)
    problems += first + second + green
    if token1 and token1 == token2:
        problems.append("canary value is hardcoded (identical across runs)")
    for args in (("red", "extra"), ("purple",)):
        proc, calls = _run(tmp_path, args, 0, script_text)
        if proc.returncode != 2:
            problems.append(f"{args}: rc={proc.returncode}, expected 2")
        if calls:
            problems.append(f"{args}: gitleaks invoked {len(calls)} times")
    after = subprocess.run(status_cmd, capture_output=True, text=True).stdout
    if after != before:
        problems.append("checked-in repository tree changed")
    return problems


def _swap_modes(text):
    return (
        text.replace("  red)\n", "  __green__)\n")
        .replace("  green)\n", "  red)\n")
        .replace("  __green__)\n", "  green)\n")
    )


MUTATIONS = [
    ("change-flag", lambda s: s.replace("--redact", "--no-redact")),
    ("remove-flag", lambda s: s.replace(" --no-banner", "")),
    ("scan-workspace", lambda s: s.replace('--source "${workdir}"', '--source "${PWD}"')),
    ("drop-trap", lambda s: s.replace("trap 'rm -rf \"${workdir}\"' EXIT\n", "")),
    ("hardcode-canary", lambda s: s.replace(
        "canary=\"ghp_$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \\n')\"",
        'canary="ghp_' + "0123456789abcdef" * 3 + '"',
    )),
    ("invert-modes", _swap_modes),
    ("accept-extra-args", lambda s: s.replace(GUARD, "")),
]


def test_checked_in_script_satisfies_contract(tmp_path):
    problems = _contract_problems(tmp_path)
    assert problems == [], "\n".join(problems)


def test_shim_records_argv_cwd_and_tree(tmp_path):
    proc, calls = _run(tmp_path, ("red",), 2)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(calls) == 1
    rec = calls[0]
    assert rec["cwd"] == str(ROOT)
    assert rec["argv"][:2] == ["detect", "--source"]
    assert set(rec["tree"]) == {"planted.txt"}
    assert TOKEN.search(rec["tree"]["planted.txt"])


@pytest.mark.parametrize(("name", "mutate"), MUTATIONS, ids=[n for n, _ in MUTATIONS])
def test_mutation_matrix(tmp_path, name, mutate):
    source = SCRIPT.read_text()
    mutated = mutate(source)
    assert mutated != source, f"mutation {name} did not modify the script"
    problems = _contract_problems(tmp_path, mutated)
    assert problems, f"mutation {name} escaped the contract checks"


@pytest.mark.parametrize("rc", [0, 1, 3, 126])
def test_red_fails_closed_on_any_rc_other_than_2(tmp_path, rc):
    proc, calls = _run(tmp_path, ("red",), rc)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert len(calls) == 1


@pytest.mark.parametrize("rc", [1, 2, 126])
def test_green_fails_closed_on_any_nonzero_rc(tmp_path, rc):
    proc, calls = _run(tmp_path, ("green",), rc)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert len(calls) == 1


def test_unknown_mode_exits_2_without_invoking_gitleaks(tmp_path):
    proc, calls = _run(tmp_path, ("purple",), 0)
    assert proc.returncode == 2
    assert calls == []
