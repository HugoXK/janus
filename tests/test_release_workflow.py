"""A tag may not publish until `tests-ok` is green on the tag's commit (#689).

`ci.yml` runs on `main`, so the commit a tag points at usually already has a
`tests-ok` check run — but `release.yml` never read it: `gate` checked the tag
against the version files and handed off to `release`, so a red — or still
queued — suite could reach PyPI, GHCR and the GitHub release page. A commit
that never ran `ci.yml` on `main` is `missing`, not silently green.

The gate reads the check runs once, through the implementation
`merge_gate.py` already uses, and distinguishes the three ways `tests-ok`
is not green: missing, unfinished, and completed with a non-success
conclusion. These are text assertions plus fixture-driven calls on that one
function; no network and no GitHub API.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


merge_gate = _load("merge_gate")

HEAD = "abcdef1234567890abcdef1234567890abcdef12"


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


JOB_HEADER = re.compile(r"^  ([A-Za-z0-9_-]+):$", re.MULTILINE)


def job_blocks(workflow: str) -> dict[str, str]:
    body = workflow.split("\njobs:\n", 1)[1]
    headers = list(JOB_HEADER.finditer(body))
    return {
        match.group(1): body[
            match.end() : (headers[i + 1].start() if i + 1 < len(headers) else len(body))
        ]
        for i, match in enumerate(headers)
    }


def _runs(*runs: dict) -> dict:
    return {"check_runs": [{"name": "tests-ok", **run} for run in runs]}


def _state(monkeypatch, payload: dict) -> tuple[str, str]:
    calls: list[str] = []

    def fake_api(path: str):
        calls.append(path)
        return payload

    monkeypatch.setattr(merge_gate, "_api", fake_api)
    state, detail = merge_gate.tests_ok_state(HEAD)
    assert calls == [f"/commits/{HEAD}/check-runs?per_page=100"], calls
    return state, detail


def test_gate_reads_tests_ok_before_the_release_job_starts() -> None:
    workflow = read(".github/workflows/release.yml")
    gate = job_blocks(workflow)["gate"]

    assert "merge_gate.py --tests-ok" in gate
    assert '"$GITHUB_SHA"' in gate
    # The gate step runs before the job that builds anything: `needs: gate`
    # orders the jobs, and the step is inside `gate`.
    assert workflow.index("--tests-ok") < workflow.index("\n  release:\n")


def test_gate_refuses_a_tag_commit_not_reachable_from_main() -> None:
    """#997: a tag on a commit main does not contain must not release."""

    workflow = read(".github/workflows/release.yml")
    gate = job_blocks(workflow)["gate"]
    step = gate[gate.index("- name: the tag commit must be reachable from main") :]

    assert 'compare/${GITHUB_SHA}...main' in step
    assert "--jq .status" in step
    # Only `ahead` (main has moved on) and `identical` (same commit) pass.
    accepted = re.search(r'case "\$status" in\n\s+([^\n)]+)\)', step)
    assert accepted is not None
    assert accepted.group(1) == "ahead|identical"
    assert "is not reachable from main" in step
    assert "could not compare" in step
    assert "GH_TOKEN: ${{ github.token }}" in step
    # Same job, before anything builds; existing read-only scopes only.
    assert workflow.index("compare/${GITHUB_SHA}...main") < workflow.index("\n  release:\n")
    assert "contents: read" in gate
    assert "checks: read" in gate
    assert "if: startsWith(github.ref, 'refs/tags/v')" in gate
    assert "workflow_dispatch:" in workflow


def test_gate_prints_the_pypi_trusted_publisher_claims() -> None:
    workflow = read(".github/workflows/release.yml")
    gate = job_blocks(workflow)["gate"]

    assert "--pypi-claims" in gate
    assert '--tag "${GITHUB_REF_NAME}"' in gate
    # The claims print before the job that publishes anything, inside `gate`.
    assert workflow.index("--pypi-claims") < workflow.index("\n  release:\n")


def test_gate_does_not_run_the_suite_a_second_time() -> None:
    workflow = read(".github/workflows/release.yml")

    assert "pytest" not in workflow
    assert "|| true" not in workflow
    assert "continue-on-error" not in workflow


def test_the_job_graph_keeps_pypi_off_the_publish_path() -> None:
    """#990: a refused PyPI upload must not skip the image or the GitHub release."""

    blocks = job_blocks(read(".github/workflows/release.yml"))

    assert "needs: gate" in blocks["release"]
    assert "needs: release" in blocks["sign"]
    assert "needs: sign" in blocks["publish-pypi"]
    # Both publish halves depend on the signed build, not on `publish-pypi`.
    assert "needs: sign" in blocks["publish-image"]
    assert "needs: publish-pypi" not in blocks["publish-image"]
    assert "needs: publish-image" in blocks["publish-github"]
    assert "needs: publish-pypi" not in blocks["publish-github"]


def test_the_pypi_outcome_is_reported_on_failure_and_skipped() -> None:
    """#990 AC: report-pypi runs even when publish-pypi failed or was skipped."""

    blocks = job_blocks(read(".github/workflows/release.yml"))
    report = blocks["report-pypi"]

    assert "needs: publish-pypi" in report
    assert "if: always()" in report
    assert "startsWith(github.ref, 'refs/tags/v')" in report
    # The row names the result of the PyPI job: success, failure or skipped.
    assert "${{ needs.publish-pypi.result }}" in report
    assert "| publish-pypi | ${PYPI_RESULT} |" in report
    assert '"$GITHUB_STEP_SUMMARY"' in report
    # Reporting writes nothing: read-only and no publish action.
    assert "contents: read" in report
    assert "gh-action-pypi-publish" not in report
    assert "action-gh-release" not in report


def test_publish_github_re_reads_the_release_after_upload() -> None:
    from scripts.check_release_assets import expected_assets

    publish = job_blocks(read(".github/workflows/release.yml"))["publish-github"]
    upload = publish.index("softprops/action-gh-release")
    assert publish.index("gh release view") > upload
    step = publish[
        publish.index("- name: the published release has the expected assets and notes") :
    ]

    assert 'gh release view "${GITHUB_REF_NAME}" --json isDraft,assets,body' in step
    assert 'view.get("isDraft") is not False' in step
    # The six expected names are the merged offline checker's `expected_assets`
    # (derived from the tag, i.e. `${GITHUB_REF_NAME#v}`), not a second list.
    assert "from check_release_assets import expected_assets" in step
    assert "expected_assets(tag)" in step
    assert set(expected_assets("v0.3.0")) == {
        "janus_market-0.3.0-py3-none-any.whl",
        "janus_market-0.3.0.tar.gz",
        "hugoxk-janus-dsh-0.3.0.tgz",
        "MANIFEST.json",
        "MANIFEST.sig",
        "SBOM.json",
    }
    assert "actual != expected" in step
    assert "| artifact | sha256 |" in step
    assert "f\"## [{version}]\" not in body" in step
    assert "raise SystemExit(1)" in step
    assert "GH_TOKEN: ${{ github.token }}" in step


def test_the_gate_asks_only_for_contents_and_checks_read() -> None:
    gate = job_blocks(read(".github/workflows/release.yml"))["gate"]

    assert "contents: read" in gate
    # Reading `/commits/{sha}/check-runs` needs the Checks scope; `contents:
    # read` alone is not enough. Nothing here writes.
    assert "checks: read" in gate
    assert "actions: write" not in gate
    assert "contents: write" not in gate


def test_a_missing_tests_ok_run_is_a_distinct_refusal(monkeypatch) -> None:
    state, detail = _state(monkeypatch, {"check_runs": []})

    assert state == "missing"
    assert "tests-ok" in detail and "missing" in detail
    assert "no check run" in detail


def test_an_unfinished_tests_ok_run_is_a_distinct_refusal(monkeypatch) -> None:
    queued, queued_detail = _state(
        monkeypatch,
        _runs({"status": "queued", "conclusion": None}),
    )
    running, running_detail = _state(
        monkeypatch,
        _runs({"status": "in_progress", "conclusion": None}),
    )

    assert queued == running == "pending"
    assert "tests-ok" in queued_detail and "pending" in queued_detail
    assert "queued" in queued_detail
    assert "in_progress" in running_detail


def test_a_red_tests_ok_run_is_a_distinct_refusal(monkeypatch) -> None:
    state, detail = _state(
        monkeypatch,
        _runs({"status": "completed", "conclusion": "failure"}),
    )

    assert state == "failure"
    assert "tests-ok" in detail and "failure" in detail


def test_a_queued_rerun_outranks_an_older_green_run(monkeypatch) -> None:
    """A re-run with no stamps yet must not be masked by the previous success."""

    payload = _runs(
        {
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-01-01T00:00:00Z",
            "completed_at": "2026-01-01T00:20:00Z",
        },
        {"status": "queued", "conclusion": None, "started_at": None, "completed_at": None},
    )
    state, detail = _state(monkeypatch, payload)

    assert state == "pending"
    assert "queued" in detail


def test_a_green_tests_ok_run_is_accepted(monkeypatch) -> None:
    state, detail = _state(
        monkeypatch,
        _runs({"status": "completed", "conclusion": "success"}),
    )

    assert state == "success"
    assert "success" in detail


def test_the_three_refusal_messages_are_distinct(monkeypatch) -> None:
    messages = [
        _state(monkeypatch, {"check_runs": []})[1],
        _state(monkeypatch, _runs({"status": "queued", "conclusion": None}))[1],
        _state(monkeypatch, _runs({"status": "completed", "conclusion": "timed_out"}))[1],
    ]

    assert len(set(messages)) == 3


@pytest.mark.parametrize(
    ("payload", "exit_code"),
    [
        ({"check_runs": []}, 1),
        (_runs({"status": "queued", "conclusion": None}), 1),
        (_runs({"status": "completed", "conclusion": "failure"}), 1),
        (_runs({"status": "completed", "conclusion": "success"}), 0),
    ],
)
def test_the_gate_cli_exit_code_follows_the_state(monkeypatch, capsys, payload, exit_code) -> None:
    monkeypatch.setattr(merge_gate, "_api", lambda path: payload)
    monkeypatch.setattr(sys, "argv", ["merge_gate.py", "--tests-ok", HEAD])

    with pytest.raises(SystemExit) as stopped:
        merge_gate.main()

    assert stopped.value.code == exit_code
    assert "tests-ok" in capsys.readouterr().out


def test_the_existing_tests_ok_helper_keeps_its_boolean_contract(monkeypatch) -> None:
    monkeypatch.setattr(
        merge_gate,
        "_api",
        lambda path: _runs({"status": "completed", "conclusion": "success"}),
    )
    assert merge_gate._tests_ok(HEAD) is True

    monkeypatch.setattr(
        merge_gate,
        "_api",
        lambda path: _runs({"status": "completed", "conclusion": "failure"}),
    )
    assert merge_gate._tests_ok(HEAD) is False
