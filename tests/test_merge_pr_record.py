"""The merge record is written inside ``scripts/merge-pr.sh`` (#563).

Every merge today gets its record typed by hand after the fact, and three
merges named in #559 have none at all. These tests drive the real script
through ``merge_pr_fixture``'s fake ``gh`` and assert the two mechanical
properties the card asks for: a failed comment POST is non-zero and names the
merge sha, and a rerun of the same merge writes exactly one record.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests import merge_pr_fixture


def _posted(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_a_failed_record_post_is_nonzero_and_names_the_merge_sha(tmp_path) -> None:
    result, log = merge_pr_fixture.run(tmp_path, extra_env={"GH_COMMENT_FAIL": "1"})

    assert result.returncode != 0
    assert "record was not written" in result.stderr
    assert merge_pr_fixture.HEAD in result.stderr
    assert any(line.startswith("pr merge") for line in log.splitlines())


def test_a_merge_writes_one_record_with_the_gate_lines_and_row(tmp_path) -> None:
    result, _ = merge_pr_fixture.run(tmp_path)

    assert result.returncode == 0, result.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    body = str(posts[0]["body"])
    assert body.startswith("## Merge record - owner/repo#12")
    assert f"gated head: {merge_pr_fixture.HEAD}" in body
    assert f"merge commit: {merge_pr_fixture.HEAD}" in body
    assert "security row: comment 7426738468 at" in body
    for path in merge_pr_fixture.GATE_PATHS:
        assert f"gate script {path} blob " in body
    assert body.count("gate script ") == 5


def test_a_rerun_does_not_write_a_second_record(tmp_path) -> None:
    first, _ = merge_pr_fixture.run(tmp_path)
    assert first.returncode == 0, first.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1

    (tmp_path / "comments.json").write_text(
        json.dumps([{"body": posts[0]["body"]}]), encoding="utf-8"
    )
    second, _ = merge_pr_fixture.run(tmp_path)

    assert second.returncode == 0, second.stderr
    assert "already present" in second.stdout
    assert len(_posted(tmp_path / "posted.jsonl")) == 1
