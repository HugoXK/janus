"""Slice 1 of #557: ``scripts/merge-pr.sh`` refuses a blocked PR by label.

The merge path used to read no label at all: ``state:hold`` / ``needs-owner`` /
``security-block`` were filtered only by the local ``auto-merge.sh`` discovery
step, so a direct ``scripts/merge-pr.sh <n>`` merged straight through a hold
(``#506`` at 2026-12-05T12:44:06Z, merged 1m45s later as ``1f462a65``).

These tests exercise the real script through the ``merge_pr_fixture`` fake
``gh``: no network, no branch, no real merge. They cover slice 1's clauses:

* AC1 — one refusal per blocking label, before the dry-run command and with no
  ``pr merge`` argv reaching the fake ``gh``;
* AC2 — the mirror case still merges at the head the gates checked;
* AC3 — no refusal text matches the three strings ``auto-merge.sh`` upgrades to
  ``--admin`` (``is expected`` / ``base branch policy prohibits`` /
  ``add the .--auto. flag``), because a refusal that looks like one of those is
  a branch-policy bypass, not a refusal;
* AC5 — the label set is read from the PR, so the refusal is not a side effect
  of the head or the verdict.
"""

from __future__ import annotations

import json
import re

import pytest

from tests import merge_pr_fixture

BLOCKING_LABELS = ("state:hold", "needs-owner", "security-block")

# auto-merge.sh:97/:125 escalate a merge-pr.sh non-zero exit to `--admin` when
# the output matches one of these; a correct refusal must never match.
BREAK_GLASS = re.compile(r"is expected|base branch policy prohibits|add the .--auto. flag")


def _merge_calls(log_text: str) -> list[str]:
    return [line for line in log_text.splitlines() if line.startswith("pr merge")]


def _refusal(label: str) -> str:
    return (
        f"merge-pr: refusing to merge #12 at {merge_pr_fixture.HEAD}: "
        f"the {label} label is set"
    )


@pytest.mark.parametrize("label", BLOCKING_LABELS)
def test_ac1_a_blocking_label_refuses_and_never_calls_pr_merge(
    tmp_path, label: str
) -> None:
    result, log = merge_pr_fixture.run(tmp_path, labels=(label,))

    assert result.returncode != 0
    assert _refusal(label) in result.stderr, result.stderr
    assert _merge_calls(log) == []
    assert "would run:" not in result.stdout


@pytest.mark.parametrize("label", BLOCKING_LABELS)
def test_ac1_the_dry_run_refuses_before_printing_the_merge_command(
    tmp_path, label: str
) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, labels=(label,), extra_env={"MERGE_PR_DRY_RUN": "1"}
    )

    assert result.returncode != 0
    assert _refusal(label) in result.stderr, result.stderr
    assert "would run:" not in result.stdout
    assert _merge_calls(log) == []


def test_ac2_the_mirror_case_merges_at_the_head_the_gates_checked(tmp_path) -> None:
    result, log = merge_pr_fixture.run(tmp_path, labels=("area:dx", "risk:T2"))

    assert result.returncode == 0, result.stderr
    merges = _merge_calls(log)
    assert len(merges) == 1, log
    assert merges[0].count("--match-head-commit") == 1, merges[0]
    assert merges[0].split()[-1] == merge_pr_fixture.HEAD
    assert "would run:" not in result.stdout


@pytest.mark.parametrize("label", BLOCKING_LABELS)
def test_ac3_the_refusal_never_matches_the_break_glass_upgrade(
    tmp_path, label: str
) -> None:
    result, _ = merge_pr_fixture.run(tmp_path, labels=(label,))

    message = result.stdout + result.stderr
    assert BREAK_GLASS.search(message) is None, message
    assert label in result.stderr


def test_ac5_the_label_set_is_read_from_the_pr_not_inferred(tmp_path) -> None:
    result, log = merge_pr_fixture.run(tmp_path, labels=("state:hold",))

    assert result.returncode != 0
    reads = [
        line for line in log.splitlines() if line.startswith("pr view") and "--json labels" in line
    ]
    assert len(reads) == 1, log
    # The refusal precedes every gate read: it cannot be a side effect of the
    # head or the verdict, which are fetched by the contents/check-runs calls.
    assert [line for line in log.splitlines() if line.startswith("api ")] == []


def test_a_failed_label_read_is_a_refusal_not_a_pass(tmp_path) -> None:
    result, log = merge_pr_fixture.run(tmp_path, labels_fail=True)

    assert result.returncode != 0
    assert "merge-pr: cannot read labels for #12" in result.stderr, result.stderr
    assert _merge_calls(log) == []
    assert "would run:" not in result.stdout


def test_a_label_payload_that_is_not_json_fails_closed(tmp_path) -> None:
    not_json = tmp_path / "not-json-labels.json"
    not_json.write_text("<html>proxy error</html>", encoding="utf-8")

    result, log = merge_pr_fixture.run(
        tmp_path, labels=("state:hold",), extra_env={"GH_LABELS": str(not_json)}
    )

    assert result.returncode != 0
    assert "merge-pr: cannot read labels for #12" in result.stderr, result.stderr
    assert _merge_calls(log) == []


# Every shape below is parseable JSON that the old `.labels[]?.name` reduced to
# no output with exit 0, so the refusal never fired and the script merged.
BAD_LABEL_PAYLOADS = [
    '{"message": "Not Found"}',
    '{"labels": "state:hold"}',
    '{"labels": null}',
    '{"labels": [{"id": 7}]}',
    '{"labels": [{"name": "state:hold"}, {"id": 7}]}',
]


@pytest.mark.parametrize("payload", BAD_LABEL_PAYLOADS)
def test_a_json_label_payload_without_named_labels_fails_closed(
    tmp_path, payload: str
) -> None:
    path = tmp_path / "labels-shape.json"
    path.write_text(payload, encoding="utf-8")

    result, log = merge_pr_fixture.run(tmp_path, extra_env={"GH_LABELS": str(path)})

    assert result.returncode != 0
    assert "merge-pr: cannot read labels for #12" in result.stderr, result.stderr
    assert _merge_calls(log) == []
    assert "would run:" not in result.stdout


def test_an_empty_label_array_is_still_a_merge(tmp_path) -> None:
    # The shape check must not turn "this PR has no labels" into a refusal.
    result, log = merge_pr_fixture.run(tmp_path, labels=())

    assert result.returncode == 0, result.stderr
    assert len(_merge_calls(log)) == 1


def test_a_hold_added_during_the_gate_run_is_seen(tmp_path) -> None:
    """#561 R1: the label set is re-read immediately before the merge argv.

    The gates take minutes, so a `state:hold` that lands after the first read
    would otherwise be outrun by the merge. The fake `gh` flips to the hold on
    the second `--json labels` call: the refusal must come from the re-read, and
    no `gh pr merge` argv may be issued.
    """

    hold = tmp_path / "hold.json"
    hold.write_text(json.dumps({"labels": [{"name": "state:hold"}]}), encoding="utf-8")
    counter = tmp_path / "labels-count"

    result, log = merge_pr_fixture.run(
        tmp_path,
        labels=(),
        extra_env={
            "GH_LABELS_HOLD": str(hold),
            "GH_LABELS_COUNT": str(counter),
            "GH_LABELS_FLIP_AFTER": "1",
        },
    )

    assert result.returncode != 0
    assert _refusal("state:hold") in result.stderr, result.stderr
    assert _merge_calls(log) == []
    assert counter.read_text(encoding="utf-8").strip() == "2", counter.read_text()


def test_a_label_that_only_contains_a_blocking_name_does_not_block(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, labels=("state:hold-later", "not-needs-owner")
    )

    assert result.returncode == 0, result.stderr
    assert len(_merge_calls(log)) == 1
