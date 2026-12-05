"""`tests-ok` must stay the single aggregate the merge path trusts (#396).

The `backlog` job can go red while `tests-ok` stays green if the job is missing
from `needs:` or from the explicit `[ "$…" = success ]` chain — the job runs
with `if: always()`, so `needs:` alone is only wiring, and the chain is the
teeth. Both are read here as text: the project has no YAML dependency and the
question is about these two spellings, not about YAML semantics.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
CHAIN = re.compile(r'^\s*\[ "\$LINT" = success \].*$', re.MULTILINE)


def _tests_ok_block() -> str:
    text = CI.read_text(encoding="utf-8")
    start = text.index("\n  tests-ok:")
    rest = text[start + 1 :]
    end = re.search(r"\n  [a-z][a-z0-9_-]*:", rest)
    return rest if end is None else rest[: end.start()]


def test_tests_ok_waits_for_backlog() -> None:
    block = _tests_ok_block()
    needs = re.search(r"^    needs: \[(.*)\]$", block, re.MULTILINE)
    assert needs is not None, "tests-ok has no needs: list (ci.yml:190)"
    names = [name.strip() for name in needs.group(1).split(",")]
    assert "backlog" in names, "tests-ok.needs must include backlog (ci.yml:190)"


def _run_chain(backlog: str) -> int:
    block = _tests_ok_block()
    match = CHAIN.search(block)
    assert match is not None, "tests-ok has no [ \"$LINT\" = success ] chain"
    env = {
        "LINT": "success",
        "TEST": "success",
        "COVERAGE": "success",
        "SCHEMA": "success",
        "BUILD": "success",
        "DSH": "success",
        "MCP": "success",
        "MCP_V1": "success",
        "IDENTITY": "success",
        "TYPES": "success",
        "STORE_GATE": "success",
        "BACKLOG": backlog,
        "PATH": "/usr/bin:/bin",
    }
    return subprocess.run(
        ["bash", "-c", match.group(0)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    ).returncode


def test_tests_ok_chain_fails_when_backlog_fails() -> None:
    assert _run_chain("failure") != 0, "tests-ok exits 0 when backlog fails"
    assert _run_chain("success") == 0


# --- #454: the row gate is a required check, and a row re-runs it -------------

MERGE_GATE = ROOT / ".github" / "workflows" / "merge-gate.yml"
GATE_SCRIPT = ROOT / ".github" / "scripts" / "merge_gate.py"


def _merge_gate_text() -> str:
    return MERGE_GATE.read_text(encoding="utf-8")


def test_merge_gate_fires_on_a_comment_but_never_on_a_plain_issue() -> None:
    text = _merge_gate_text()

    assert "issue_comment:" in text
    assert "types: [created, edited]" in text
    assert (
        "if: github.event_name != 'issue_comment' || github.event.issue.pull_request != null"
    ) in text, "a comment on a plain issue would run the merge gate"


def test_merge_gate_comment_path_reruns_the_pr_run_instead_of_making_a_check() -> None:
    text = _merge_gate_text()

    # One step per event shape: the gate evaluates on pull_request*, the comment
    # path only re-runs, so it cannot land a check off the PR head.
    assert "if: github.event_name != 'issue_comment'" in text
    assert "if: github.event_name == 'issue_comment'" in text
    assert "--rerun-from-comment" in text
    assert "github.event.comment.user.login" in text
    assert "github.event.comment.body" in text
    assert "check-runs" not in text, "a comment must not create its own check"

    # The re-run API call itself lives in the base copy of the script, which a PR
    # cannot rewrite (`bootstrap`): it must post to the selected run's rerun. The
    # unit tests in test_security_row.py prove no other POST is made.
    script = GATE_SCRIPT.read_text(encoding="utf-8")
    assert '"/actions/runs/{run_id}/rerun"' in script
    assert "&event=pull_request&per_page=1" in script


def test_merge_gate_payload_expressions_are_two_shape_safe() -> None:
    text = _merge_gate_text()

    assert "github.event.pull_request.number || github.event.issue.number" in text
    assert "ref: ${{ github.event.pull_request.base.sha || github.sha }}" in text
    assert "head.sha }}" not in text, "the base checkout must never use the PR head"
    assert "actions: write" in text


def test_merge_gate_guards_come_from_the_python_definitions() -> None:
    # The comment trigger is a public input channel, so the shapes and the
    # allowlist are defined once, in Python, and asserted here by identity
    # rather than copied: a looser YAML regex would not see these names.
    script = GATE_SCRIPT.read_text(encoding="utf-8")

    assert "COMMENT_TRIGGER_RE" in script
    assert "BLOCK_SENTENCE_RE.pattern" in script
    assert "CLEAR_SENTENCE_RE.pattern" in script
    assert "CLEAR_HEADER_RE.pattern" in script
    assert "login not in SECURITY_LOGINS" in script
    # The no-argument branch must evaluate the row without an argv flag.
    assert 'require_row = "--require-security-row" in argv or veto_pr is None' in script
