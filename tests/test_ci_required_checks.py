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


# --- #454: the row comment reaches the required check ------------------------

MERGE_GATE = ROOT / ".github" / "workflows" / "merge-gate.yml"


def _merge_gate_text() -> str:
    return MERGE_GATE.read_text(encoding="utf-8")


def test_merge_gate_reruns_on_a_row_comment() -> None:
    text = _merge_gate_text()
    assert re.search(r"^  issue_comment:\n    types: \[created, edited\]$", text, re.M)
    assert "github.event.issue.pull_request != null" in text
    assert "--rerun-on-comment" in text


def test_merge_gate_comment_path_names_the_pr_and_stays_on_the_base() -> None:
    text = _merge_gate_text()
    assert "github.event.pull_request.number || github.event.issue.number" in text
    assert "github.event.pull_request.base.sha || github.sha" in text
    assert "github.event.issue.number" in text


def test_merge_gate_comment_path_can_rerun_and_creates_no_check() -> None:
    text = _merge_gate_text()
    assert "actions: write" in text
    assert "/check-runs" not in text
    # The row is no longer flag-conditional, so the workflow must not rely on
    # the old flag (#454).
    assert "--require-security-row" not in text
