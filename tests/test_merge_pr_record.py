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
    assert f"merge commit: {merge_pr_fixture.merge_sha(tmp_path)}" in body
    assert merge_pr_fixture.merge_sha(tmp_path) != merge_pr_fixture.HEAD
    assert "security row: comment 7426738468 at" in body
    for path in merge_pr_fixture.GATE_PATHS:
        assert f"gate script {path} blob " in body
    assert body.count("gate script ") == 5


MERGED_RERUN = {"GH_STATE": "MERGED", "GH_STATE_MERGED": "1"}


def test_a_merged_rerun_refuses_when_the_merge_sha_is_not_a_descendant(
    tmp_path,
) -> None:
    """The replay path must not pair the gated head with a stranger (#641 D1)."""

    orphan = merge_pr_fixture.ORPHAN_HEAD
    result, _ = merge_pr_fixture.run(
        tmp_path, extra_env={**MERGED_RERUN, "GH_MERGE_SHA": orphan}
    )

    assert result.returncode != 0
    assert "not an ancestor" in result.stderr
    assert merge_pr_fixture.HEAD[:12] in result.stderr
    assert orphan[:12] in result.stderr
    assert "record was not written" in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_fresh_merge_refuses_when_the_returned_merge_sha_is_not_a_descendant(
    tmp_path,
) -> None:
    """A merge that returns an unrelated sha must not get a record (#641 D1)."""

    orphan = merge_pr_fixture.ORPHAN_HEAD
    result, log = merge_pr_fixture.run(tmp_path, extra_env={"GH_MERGE_SHA": orphan})

    assert result.returncode != 0
    assert "not an ancestor" in result.stderr
    assert orphan[:12] in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []
    assert any(line.startswith("pr merge") for line in log.splitlines())


def test_a_branch_delete_failure_after_merge_still_writes_the_record(
    tmp_path,
) -> None:
    """The ``#635`` failure: the merge landed, the delete 404'd, no record (#641 D2)."""

    result, _ = merge_pr_fixture.run(
        tmp_path, extra_env={"GH_MERGE_DELETE_FAIL": "1"}
    )

    assert result.returncode == 0, result.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    assert f"merge commit: {merge_pr_fixture.merge_sha(tmp_path)}" in str(posts[0]["body"])
    combined = result.stdout + result.stderr
    assert "branch delete" in combined, combined


def test_a_failed_merge_writes_no_record(tmp_path) -> None:
    """The D2 fix must not swallow a merge that did not land (#641 AC5)."""

    result, _ = merge_pr_fixture.run(tmp_path, extra_env={"GH_MERGE_EXIT": "1"})

    assert result.returncode != 0
    assert _posted(tmp_path / "posted.jsonl") == []



def test_a_rerun_does_not_write_a_second_record(tmp_path) -> None:
    """The second run is a merged PR, and the fake now merges like the real gh.

    #592: the fake used to let ``pr merge`` succeed twice, which is exactly why
    the missing guard went unnoticed — the real ``gh pr merge`` exits non-zero on
    an already-merged PR, so the record could never be repaired. With the fake
    fixed, this only passes because the script reads ``state`` and skips the
    merge instead of dying on it.
    """

    first, first_log = merge_pr_fixture.run(tmp_path)
    assert first.returncode == 0, first.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1

    (tmp_path / "comments.json").write_text(
        json.dumps([{"body": posts[0]["body"]}]), encoding="utf-8"
    )
    second, log = merge_pr_fixture.run(tmp_path, extra_env=MERGED_RERUN)

    assert second.returncode == 0, second.stderr
    assert "already merged" in second.stdout
    assert "not merging again" in second.stdout
    rerun = log.splitlines()[len(first_log.splitlines()) :]
    assert not any(line.startswith("pr merge") for line in rerun), rerun
    assert len(_posted(tmp_path / "posted.jsonl")) == 1


def test_a_rerun_after_a_failed_record_post_writes_it_once(tmp_path) -> None:
    """A lost record POST is recoverable by running the script again (#592)."""

    first, _ = merge_pr_fixture.run(tmp_path, extra_env={"GH_COMMENT_FAIL": "1"})
    assert first.returncode != 0
    assert "record was not written" in first.stderr

    second, _ = merge_pr_fixture.run(tmp_path, extra_env=MERGED_RERUN)

    assert second.returncode == 0, second.stderr
    assert "not merging again" in second.stdout
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    assert f"merge commit: {merge_pr_fixture.merge_sha(tmp_path)}" in str(posts[0]["body"])


def test_marker_lookup_survives_more_than_one_page_of_comments(tmp_path) -> None:
    """A record on page two must still stop a second one (#592).

    The fake answers with two arrays (the shape ``gh api --paginate`` produces),
    and the first page carries no marker: a page-one-only lookup reads zero and
    posts a duplicate.
    """

    first, _ = merge_pr_fixture.run(tmp_path)
    assert first.returncode == 0, first.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1

    filler = [{"body": f"chatter {index}"} for index in range(100)]
    (tmp_path / "comments.json").write_text(
        json.dumps(filler) + "\n" + json.dumps([{"body": posts[0]["body"]}]),
        encoding="utf-8",
    )
    second, log = merge_pr_fixture.run(tmp_path, extra_env=MERGED_RERUN)

    assert second.returncode == 0, second.stderr
    assert "already present" in second.stdout
    assert "--paginate" in log, log
    assert len(_posted(tmp_path / "posted.jsonl")) == 1


def test_a_record_is_refused_when_the_second_parent_is_another_head(tmp_path) -> None:
    """Containment is not identity (#654 F1).

    The merge commit's first parent is the gated head, so `--is-ancestor` says
    yes, but its second parent — the head the merge actually took — is the
    orphan. A record here would name a merge that merged something else.
    """

    result, _ = merge_pr_fixture.run(
        tmp_path,
        merge_parents=(merge_pr_fixture.HEAD, merge_pr_fixture.ORPHAN_HEAD),
    )

    assert result.returncode != 0
    assert merge_pr_fixture.HEAD[:12] in result.stderr
    assert merge_pr_fixture.ORPHAN_HEAD[:12] in result.stderr
    assert "record was not written" in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_merged_rerun_refuses_a_second_parent_that_is_another_head(tmp_path) -> None:
    """The same guard must sit on the replay path, not only the fresh merge."""

    result, _ = merge_pr_fixture.run(
        tmp_path,
        extra_env=MERGED_RERUN,
        merge_parents=(merge_pr_fixture.HEAD, merge_pr_fixture.ORPHAN_HEAD),
    )

    assert result.returncode != 0
    assert "record was not written" in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_record_is_refused_when_the_merge_commit_has_one_parent(tmp_path) -> None:
    """A single-parent commit is not what `gh pr merge --merge` produces."""

    result, _ = merge_pr_fixture.run(tmp_path, merge_parents=(merge_pr_fixture.HEAD,))

    assert result.returncode != 0
    assert "no second parent" in result.stderr
    assert "record was not written" in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_the_accept_path_binds_the_record_to_a_distinct_merge_commit(tmp_path) -> None:
    """AC3: the merge commit is not the gated head, and the body names both.

    With the fixture defaulting to a real merge commit, swapping the
    `--is-ancestor` arguments has to fail this test.
    """

    result, _ = merge_pr_fixture.run(tmp_path)
    merge = merge_pr_fixture.merge_sha(tmp_path)

    assert result.returncode == 0, result.stderr
    assert merge != merge_pr_fixture.HEAD
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    body = str(posts[0]["body"])
    assert f"gated head: {merge_pr_fixture.HEAD}" in body
    assert f"merge commit: {merge}" in body


# --- #654: the record proves identity, not merely containment ---------------


def _two_parent_merge_of_another_head(tmp_path: Path) -> str:
    """A merge whose first parent is the gated head and second is the orphan."""

    checkout = merge_pr_fixture.build(tmp_path)[0]
    return merge_pr_fixture.commit_merge(
        checkout, first=merge_pr_fixture.HEAD, second=merge_pr_fixture.ORPHAN_HEAD
    )


def test_a_merged_rerun_refuses_a_merge_of_another_head(tmp_path) -> None:
    """Containment is true (HEAD is `^1`), identity is false (`^2` is another head)."""

    bad = _two_parent_merge_of_another_head(tmp_path)
    result, _ = merge_pr_fixture.run(
        tmp_path, extra_env={**MERGED_RERUN, "GH_MERGE_SHA": bad}
    )

    assert result.returncode != 0
    assert "second parent" in result.stderr
    assert merge_pr_fixture.HEAD[:12] in result.stderr
    assert bad[:12] in result.stderr
    assert "record was not written" in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_fresh_merge_refuses_a_merge_of_another_head(tmp_path) -> None:
    """The same guard runs on the fresh-merge path before the record POST."""

    bad = _two_parent_merge_of_another_head(tmp_path)
    result, log = merge_pr_fixture.run(tmp_path, extra_env={"GH_MERGE_SHA": bad})

    assert result.returncode != 0
    assert "second parent" in result.stderr
    assert merge_pr_fixture.HEAD[:12] in result.stderr
    assert bad[:12] in result.stderr
    assert "record was not written" in result.stderr
    assert any(line.startswith("pr merge") for line in log.splitlines())
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_merge_commit_without_a_second_parent_is_refused(tmp_path) -> None:
    """A one-parent commit is not the shape `gh pr merge --merge` produces."""

    checkout = merge_pr_fixture.build(tmp_path)[0]
    single = merge_pr_fixture.commit_merge(checkout, first=merge_pr_fixture.HEAD)
    result, _ = merge_pr_fixture.run(tmp_path, extra_env={"GH_MERGE_SHA": single})

    assert result.returncode != 0
    assert "no second parent" in result.stderr
    assert merge_pr_fixture.HEAD[:12] in result.stderr
    assert single[:12] in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_the_accept_path_pins_a_merge_that_is_not_the_gated_head(tmp_path) -> None:
    """`M != HEAD` and `M^2 == HEAD`: reversing the ancestry arguments goes red."""

    result, _ = merge_pr_fixture.run(tmp_path)

    assert result.returncode == 0, result.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    body = str(posts[0]["body"])
    merge = merge_pr_fixture.default_merge_sha(tmp_path)
    assert merge != merge_pr_fixture.HEAD
    assert f"gated head: {merge_pr_fixture.HEAD}" in body
    assert f"merge commit: {merge}" in body
