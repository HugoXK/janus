"""#689: a tag must not publish while ``tests-ok`` is red or still deciding.

``release.yml`` published from a tag whose only gate was the version-file match.
``ci.yml`` also runs on a tag push, so a tag whose suite was red — or still
queued — reached a registry, a container tag and a GitHub release. These are
text assertions on purpose: no network, no ``actionlint``, no GitHub API, so the
test fails in the same second the check-run read stops being the first refusal
in the ``gate`` job.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_release_wiring import job_blocks

REPO_ROOT = Path(__file__).resolve().parents[1]

MISSING = "release gate: no tests-ok check run at"
NOT_FINISHED = "not completed; refusing to publish"
NOT_GREEN = "concluded ${conclusion}; refusing to publish"


def read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def gate_block() -> str:
    return job_blocks(read(".github/workflows/release.yml"))["gate"]


def test_the_gate_reads_the_tests_ok_check_run_for_the_tag_commit() -> None:
    gate = gate_block()

    assert "check-runs?per_page=100" in gate, (
        "the gate no longer reads the check runs for the tag's commit"
    )
    assert 'select(.name == "tests-ok")' in gate, (
        "the read must filter on the exact check-run name `tests-ok`"
    )
    assert "--paginate" in gate, "a paginated read must not silently see page one"
    assert "${GITHUB_SHA}" in gate, "the run must be read for the tag's commit"
    assert "GH_TOKEN: ${{ github.token }}" in gate


def test_the_three_refusals_are_distinct_and_name_their_state() -> None:
    gate = gate_block()

    # A missing run, a not-finished run and a finished-but-not-successful run
    # are three separate exits, not one `if not green`.
    assert MISSING in gate
    assert NOT_FINISHED in gate
    assert NOT_GREEN in gate
    assert gate.index(MISSING) < gate.index(NOT_FINISHED) < gate.index(NOT_GREEN)
    assert "refusing to publish" in gate


def test_a_refusal_keeps_the_publish_jobs_from_starting() -> None:
    blocks = job_blocks(read(".github/workflows/release.yml"))

    # `release` is the only job that starts the publish chain, and it waits on
    # the gate: the refusal exits the gate job non-zero.
    assert "needs: gate" in blocks["release"]
    assert "needs: release" in blocks["sign"]
    # Fail open would undo the card: a red or unfinished tests-ok must not be
    # downgraded to a warning.
    gate = blocks["gate"]
    assert "continue-on-error" not in gate
    assert "|| true" not in gate
    assert "|| echo" not in gate


def test_the_gate_gains_only_the_read_scope_it_needs() -> None:
    gate = gate_block()

    assert "checks: read" in gate, "reading check runs is the `checks` scope"
    assert "actions: write" not in gate, "a refused gate must not re-run anything"
    assert "${{ secrets." not in gate, "the job token is enough; no stored PAT"


def test_the_suite_is_not_run_a_second_time_in_the_release_workflow() -> None:
    workflow = read(".github/workflows/release.yml")

    # The direction is release -> tests, not tests -> release: the gate reads
    # the check run instead of running the suite again with a different
    # working directory and a different set of extras.
    assert "pytest" not in workflow
