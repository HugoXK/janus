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


def _run_chain(
    backlog: str, docs: str = "success", postgres: str = "success"
) -> int:
    block = _tests_ok_block()
    match = CHAIN.search(block)
    assert match is not None, "tests-ok has no [ \"$LINT\" = success ] chain"
    env = {
        "LINT": "success",
        "SHELLCHECK": "success",
        "TEST": "success",
        "POSTGRES": postgres,
        "COVERAGE": "success",
        "SCHEMA": "success",
        "DOCS": docs,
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


def test_tests_ok_waits_for_backlog() -> None:
    block = _tests_ok_block()
    needs = re.search(r"^    needs: \[(.*)\]$", block, re.MULTILINE)
    assert needs is not None, "tests-ok has no needs: list (ci.yml:190)"
    names = [name.strip() for name in needs.group(1).split(",")]
    assert "backlog" in names, "tests-ok.needs must include backlog (ci.yml:190)"
    assert "postgres" in names, "tests-ok.needs must include postgres"


def test_tests_ok_prints_the_postgres_gate() -> None:
    block = _tests_ok_block()
    assert "POSTGRES: ${{ needs.postgres.result }}" in block
    assert "postgres=$POSTGRES" in block


def test_postgres_job_runs_the_contract_suite_against_a_service() -> None:
    text = CI.read_text(encoding="utf-8")
    start = text.index("\n  postgres:")
    rest = text[start + 1 :]
    end = re.search(r"\n  [a-z][a-z0-9_-]*:", rest)
    block = rest if end is None else rest[: end.start()]

    assert "image: postgres:16" in block
    assert "--extra postgres" in block
    assert "JANUS_TEST_PG_DSN: postgresql://" in block
    assert "tests/test_store_contract.py" in block


def test_tests_ok_chain_fails_when_postgres_fails() -> None:
    assert _run_chain("success", postgres="failure") != 0, (
        "tests-ok exits 0 when postgres fails"
    )
    assert _run_chain("success", postgres="success") == 0


def test_tests_ok_chain_fails_when_backlog_fails() -> None:
    assert _run_chain("failure") != 0, "tests-ok exits 0 when backlog fails"
    assert _run_chain("success") == 0


def test_tests_ok_chain_fails_when_docs_fails() -> None:
    assert _run_chain("success", "failure") != 0, "tests-ok exits 0 when docs fails"
    assert _run_chain("success", "success") == 0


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


# --- dependency audit: blocking, pinned, and scoped to the locked set (#461) ---
#
# The same text-not-YAML approach: the question is whether these spellings are
# present in the `dependencies` job block of `security.yml`, and whether each
# half-fix is caught on its own. `sbom` also carries `continue-on-error`, so the
# block is parsed, never the file.

SECURITY = ROOT / ".github" / "workflows" / "security.yml"
AUDIT_PIN = re.compile(r"pip-audit==\d+\.\d+\.\d+")
# The export is written to the runner's temp dir, never into the checkout: it is
# a build artefact of the job, not a file the repository gains (#461 condition).
AUDIT_EXPORT = re.compile(r'-o "\$RUNNER_TEMP/requirements-audit\.txt"')
AUDIT_NONEMPTY = re.compile(r'test -s "\$RUNNER_TEMP/requirements-audit\.txt"')
AUDIT_TARGET = re.compile(r'-r "\$RUNNER_TEMP/requirements-audit\.txt"')


def _security_job(name: str) -> str:
    text = SECURITY.read_text(encoding="utf-8")
    start = text.find(f"\n  {name}:")
    assert start >= 0, f"security.yml has no {name!r} job any more"
    rest = text[start + 1 :]
    end = re.search(r"\n  [a-z][a-z0-9_-]*:", rest)
    return rest if end is None else rest[: end.start()]


def _audit_violations(block: str) -> list[str]:
    violations: list[str] = []
    if "continue-on-error" in block:
        violations.append(
            "continue-on-error still on the job: a finding cannot fail anything"
        )
    if "advisory" in block:
        violations.append("the job name still says advisory while behaving as one")
    if AUDIT_PIN.search(block) is None:
        violations.append("the scanner is unpinned: 'clean' moves under the repo")
    if "uv export" not in block:
        violations.append(
            "the job does not export the dependency set (uv export), so the "
            "audit target is the runner's interpreter, not the project"
        )
    if AUDIT_EXPORT.search(block) is None:
        violations.append(
            "the export is not written under $RUNNER_TEMP, so the job leaves an "
            "artefact in the checkout"
        )
    if AUDIT_NONEMPTY.search(block) is None:
        violations.append(
            "nothing asserts the export is non-empty: an empty file passes and "
            "the audit then covers zero packages"
        )
    if "|| true" in block:
        violations.append("'|| true' swallows a failed export and the job stays green")
    if AUDIT_TARGET.search(block) is None:
        violations.append(
            "pip-audit does not read the exported file, so it audits its own venv"
        )
    if "requirements-audit" in (ROOT / ".gitignore").read_text(encoding="utf-8"):
        violations.append(
            "the artefact was added to .gitignore instead of kept out of the tree"
        )
    return violations


def test_dependency_audit_is_blocking_pinned_and_scoped() -> None:
    assert _audit_violations(_security_job("dependencies")) == []


def _audit_after(single_change: tuple[str, str]) -> list[str]:
    block = _security_job("dependencies")
    old, new = single_change
    assert old in block, f"fixture drifted: {old!r} is not in the job block"
    return _audit_violations(block.replace(old, new))


def test_each_half_fix_of_the_audit_is_caught_on_its_own() -> None:
    mutations = [
        ("    steps:\n", "    continue-on-error: true\n    steps:\n"),
        ("pip-audit==2.10.1", "pip-audit"),
        ("name: dependency audit\n", "name: dependency audit (advisory)\n"),
        ('        run: uvx pip-audit==2.10.1 -r "$RUNNER_TEMP/requirements-audit.txt"',
         "        run: uvx pip-audit==2.10.1"),
        ("uv export", "uv pip list"),
        ('\n          test -s "$RUNNER_TEMP/requirements-audit.txt"', ""),
        ('-o "$RUNNER_TEMP/requirements-audit.txt"', "-o requirements-audit.txt"),
        ('-o "$RUNNER_TEMP/requirements-audit.txt"',
         '-o "$RUNNER_TEMP/requirements-audit.txt" || true'),
    ]
    for mutation in mutations:
        assert _audit_after(mutation), f"half-fix not caught: {mutation[1]!r}"
