"""The merge wrapper's advisory, row-shape and authorization rules (#708).

The merge path accepted `mergeable_state=unstable` without reading which
context failed, wrote a record when the veto gate printed no row, skipped a
suffixed security row instead of binding it, and picked the oldest
`chief-merge-authorization` status because the API happens to return newest
first. These tests pin the corrected behaviour through the real script and the
fake ``gh`` fixture.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import merge_pr_fixture

ADVISORY = "sbom (CycloneDX, advisory)"
OTHER_HEAD = "c" * 40


def _posted(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _mergeable(tmp_path: Path, state: str) -> dict[str, str]:
    path = tmp_path / "mergeable.txt"
    path.write_text(f"true\t{state}\n", encoding="utf-8")
    return {"GH_MERGEABLE_FILE": str(path)}


def _failing(name: str, *, head: str = merge_pr_fixture.HEAD) -> list[dict]:
    return merge_pr_fixture.default_check_runs() + [
        merge_pr_fixture.check_run(name, "failure", "2026-11-30T04:00:00Z", head=head)
    ]


def _status(status_id: int, created_at: str) -> dict:
    return {
        "id": status_id,
        "context": "chief-merge-authorization",
        "created_at": created_at,
    }


def test_unstable_with_an_unlisted_failure_refuses_and_names_it(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path,
        check_runs=_failing("docs"),
        extra_env=_mergeable(tmp_path, "unstable"),
    )

    assert result.returncode != 0
    assert "unstable" in result.stderr
    assert "docs" in result.stderr
    assert "not in the advisory allowlist" in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []


def test_unstable_with_a_listed_advisory_failure_merges(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path,
        check_runs=_failing(ADVISORY),
        extra_env=_mergeable(tmp_path, "unstable"),
    )

    assert result.returncode == 0, result.stderr
    assert any(line.startswith("pr merge") for line in log.splitlines())
    assert len(_posted(tmp_path / "posted.jsonl")) == 1


def test_a_security_context_may_never_be_advisory_even_when_listed(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path,
        check_runs=_failing("secret scan"),
        advisory_allowlist="secret scan\n",
        extra_env=_mergeable(tmp_path, "unstable"),
    )

    assert result.returncode != 0
    assert "secret scan" in result.stderr
    assert "security context" in result.stderr
    assert "may never be advisory" in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []


def test_unstable_without_the_allowlist_refuses_and_names_the_file(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path,
        check_runs=_failing(ADVISORY),
        allowlist_missing=True,
        extra_env=_mergeable(tmp_path, "unstable"),
    )

    assert result.returncode != 0
    assert "advisory allowlist" in result.stderr
    assert "merge-pr-advisory-checks.txt" in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_clean_head_never_reads_the_allowlist(tmp_path) -> None:
    result, log = merge_pr_fixture.run(tmp_path, allowlist_missing=True)

    assert result.returncode == 0, result.stderr
    assert any(line.startswith("pr merge") for line in log.splitlines())


@pytest.mark.parametrize(
    "statuses",
    [
        [
            _status(60872140094, "2026-12-05T15:36:50Z"),
            _status(60871108419, "2026-12-05T15:27:21Z"),
        ],
        [
            _status(60871108419, "2026-12-05T15:27:21Z"),
            _status(60872140094, "2026-12-05T15:36:50Z"),
        ],
    ],
)
def test_the_newest_authorization_is_recorded_regardless_of_api_order(
    tmp_path, statuses
) -> None:
    result, _ = merge_pr_fixture.run(tmp_path, statuses=statuses)

    assert result.returncode == 0, result.stderr
    body = str(_posted(tmp_path / "posted.jsonl")[0]["body"])
    assert "chief-merge-authorization: status 60872140094" in body
    assert "status 60871108419" not in body


def test_a_silent_gate_refuses_before_the_merge_and_posts_no_record(tmp_path) -> None:
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env={"STUB_SECURITY_ROW": " "}
    )

    assert result.returncode != 0
    assert "printed no 'security row:' line" in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []


def test_an_unbindable_row_refuses_instead_of_being_skipped(tmp_path) -> None:
    row = "security row: comment 1 at abc — expected a first line"
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env={"STUB_SECURITY_ROW": row}
    )

    assert result.returncode != 0
    assert "does not name" in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_suffixed_row_binds_and_is_carried_into_the_record(tmp_path) -> None:
    row = (
        f"security row: comment 7426738468 at {merge_pr_fixture.HEAD}"
        " — risk floor: T2 > declared T1"
    )
    result, _ = merge_pr_fixture.run(
        tmp_path, extra_env={"STUB_SECURITY_ROW": row}
    )

    assert result.returncode == 0, result.stderr
    body = str(_posted(tmp_path / "posted.jsonl")[0]["body"])
    assert row in body


def test_a_suffixed_row_for_another_head_refuses_naming_both(tmp_path) -> None:
    row = f"security row: comment 7426738468 at {OTHER_HEAD} — risk floor"
    result, log = merge_pr_fixture.run(
        tmp_path, extra_env={"STUB_SECURITY_ROW": row}
    )

    assert result.returncode != 0
    assert merge_pr_fixture.HEAD in result.stderr
    assert OTHER_HEAD in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []
