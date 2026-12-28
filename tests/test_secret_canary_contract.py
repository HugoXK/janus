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
TOKEN_SHAPE = r"ghp_[0-9a-f]{48}"
TOKEN = re.compile(rf"\A{TOKEN_SHAPE}\Z")
TOKEN_ANYWHERE = re.compile(TOKEN_SHAPE)
PLANTED = re.compile(r'token = "([^"]*)"')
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
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(exist_ok=True)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", TMPDIR=str(scratch),
               FAKE_GITLEAKS_OUT=str(record), FAKE_GITLEAKS_RC=str(rc))
    proc = subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                          env=env, cwd=ROOT)
    calls = [json.loads(p.read_text()) for p in sorted(record.glob("call-*.json"))] if record.exists() else []
    return proc, calls, scratch


def _cleanup_problems(scratch, calls):
    problems = []
    scratch_path = scratch.resolve()
    for rec in calls:
        source = rec.get("source")
        if not source:
            continue
        path = Path(source).resolve()
        if path.is_relative_to(scratch_path) and path.exists():
            problems.append(f"scanned throwaway workdir was not removed: {source}")
    leftovers = sorted(p.name for p in scratch.iterdir())
    if leftovers:
        problems.append(f"throwaway entries left behind in TMPDIR: {leftovers}")
        for entry in scratch.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    return problems


def _check(tmp_path, args, rc, expect_rc, tree_expect, script_text=None):
    proc, calls, scratch = _run(tmp_path, args, rc, script_text)
    problems = []
    if proc.returncode != expect_rc:
        problems.append(f"{args}: rc={proc.returncode}, expected {expect_rc}")
    if len(calls) != 1:
        problems.append(f"{args}: gitleaks invoked {len(calls)} times")
        problems += _cleanup_problems(scratch, calls)
        return problems, None
    rec = calls[0]
    source = rec["source"]
    path = Path(source).resolve() if source else None
    scratch_path = scratch.resolve()
    if path is None or not path.is_relative_to(scratch_path) or path.is_relative_to(ROOT.resolve()):
        problems.append(f"{args}: scanned tree {source!r} is not in a throwaway tmp dir")
    problems += _cleanup_problems(scratch, calls)
    if rec["commits"] != 1:
        problems.append(f"{args}: throwaway repo has {rec['commits']} commit(s)")
    tree = rec["tree"] or {}
    if set(tree) != {"planted.txt"}:
        problems.append(f"{args}: single commit files = {sorted(tree)}")
    expected = ["detect", "--source", source, "--no-banner", "--redact", "--exit-code", "2"]
    if rec["argv"] != expected:
        problems.append(f"{args}: argv {rec['argv']!r} != {expected!r}")
    token = None
    if tree_expect == "red":
        values = PLANTED.findall(tree.get("planted.txt", ""))
        if len(values) != 1:
            problems.append(f"{args}: planted tree has {len(values)} canary token assignments")
        else:
            token = values[0]
            if not TOKEN.fullmatch(token):
                problems.append(
                    f"{args}: planted canary {token!r} does not match the anchored shape {TOKEN.pattern}"
                )
    elif tree_expect == "green" and TOKEN_ANYWHERE.search("\n".join(tree.values())):
        problems.append(f"{args}: green tree contains a credential-shaped token")
    return problems, token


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
    for args, scanner_rc, expect_rc in ((("red",), 0, 1), (("green",), 1, 1)):
        proc, calls, scratch = _run(tmp_path, args, scanner_rc, script_text)
        label = f"{args} with gitleaks rc={scanner_rc}"
        if proc.returncode != expect_rc:
            problems.append(f"{label}: rc={proc.returncode}, expected {expect_rc}")
        if len(calls) != 1:
            problems.append(f"{label}: gitleaks invoked {len(calls)} times")
        problems += [f"{label}: {p}" for p in _cleanup_problems(scratch, calls)]
    for args in (("red", "extra"), ("purple",)):
        proc, calls, scratch = _run(tmp_path, args, 0, script_text)
        if proc.returncode != 2:
            problems.append(f"{args}: rc={proc.returncode}, expected 2")
        if calls:
            problems.append(f"{args}: gitleaks invoked {len(calls)} times")
        problems += [f"{args}: {p}" for p in _cleanup_problems(scratch, calls)]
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


def _drop_exit_trap_on_failure(text):
    marker = 'workdir="$(mktemp -d)"\n'
    before, rest = text.split(marker, 1)
    rest = rest.replace("  exit 1\n", "  trap - EXIT\n  exit 1\n")
    rest = rest.replace("    exit 2\n", "    trap - EXIT\n    exit 2\n")
    return before + marker + rest


MUTATIONS = [
    ("change-flag", lambda s: s.replace("--redact", "--no-redact")),
    ("remove-flag", lambda s: s.replace(" --no-banner", "")),
    ("scan-workspace", lambda s: s.replace('--source "${workdir}"', '--source "${PWD}"')),
    ("drop-trap", lambda s: s.replace("trap 'rm -rf \"${workdir}\"' EXIT\n", "")),
    ("drop-trap-on-failure", _drop_exit_trap_on_failure),
    ("append-token-suffix", lambda s: s.replace(
        'printf \'token = "%s"\\n\' "${canary}"',
        'printf \'token = "%sEXTRA"\\n\' "${canary}"',
    )),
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
    proc, calls, scratch = _run(tmp_path, ("red",), 2)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(calls) == 1
    rec = calls[0]
    assert rec["source"]
    assert rec["cwd"] == str(ROOT)
    assert rec["argv"][:2] == ["detect", "--source"]
    assert set(rec["tree"]) == {"planted.txt"}
    values = PLANTED.findall(rec["tree"]["planted.txt"])
    assert len(values) == 1
    assert TOKEN.fullmatch(values[0])
    assert _cleanup_problems(scratch, calls) == []


def test_red_and_green_planted_token_shape_is_anchored(tmp_path):
    red_proc, red_calls, red_scratch = _run(tmp_path, ("red",), 2)
    assert red_proc.returncode == 0, red_proc.stdout + red_proc.stderr
    assert len(red_calls) == 1
    values = PLANTED.findall(red_calls[0]["tree"]["planted.txt"])
    assert len(values) == 1
    assert re.fullmatch(r"ghp_[0-9a-f]{48}", values[0])
    assert _cleanup_problems(red_scratch, red_calls) == []
    green_proc, green_calls, green_scratch = _run(tmp_path, ("green",), 0)
    assert green_proc.returncode == 0, green_proc.stdout + green_proc.stderr
    assert len(green_calls) == 1
    assert not TOKEN_ANYWHERE.search("\n".join(green_calls[0]["tree"].values()))
    assert _cleanup_problems(green_scratch, green_calls) == []


@pytest.mark.parametrize(("name", "mutate"), MUTATIONS, ids=[n for n, _ in MUTATIONS])
def test_mutation_matrix(tmp_path, name, mutate):
    source = SCRIPT.read_text()
    mutated = mutate(source)
    assert mutated != source, f"mutation {name} did not modify the script"
    problems = _contract_problems(tmp_path, mutated)
    assert problems, f"mutation {name} escaped the contract checks"


@pytest.mark.parametrize("rc", [0, 1, 3, 126])
def test_red_fails_closed_on_any_rc_other_than_2(tmp_path, rc):
    proc, calls, scratch = _run(tmp_path, ("red",), rc)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert len(calls) == 1
    assert _cleanup_problems(scratch, calls) == []


@pytest.mark.parametrize("rc", [1, 2, 126])
def test_green_fails_closed_on_any_nonzero_rc(tmp_path, rc):
    proc, calls, scratch = _run(tmp_path, ("green",), rc)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert len(calls) == 1
    assert _cleanup_problems(scratch, calls) == []


def test_unknown_mode_exits_2_without_invoking_gitleaks(tmp_path):
    proc, calls, scratch = _run(tmp_path, ("purple",), 0)
    assert proc.returncode == 2
    assert calls == []
    assert _cleanup_problems(scratch, calls) == []
