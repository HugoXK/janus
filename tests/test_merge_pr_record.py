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
    assert f"merge commit: {merge_pr_fixture.default_merge_sha(tmp_path)}" in body
    assert merge_pr_fixture.default_merge_sha(tmp_path) != merge_pr_fixture.HEAD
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
    assert (
        f"merge commit: {merge_pr_fixture.default_merge_sha(tmp_path)}"
        in str(posts[0]["body"])
    )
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
    assert (
        f"merge commit: {merge_pr_fixture.default_merge_sha(tmp_path)}"
        in str(posts[0]["body"])
    )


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


# --- #654: the record proves identity, not merely containment ---------------


def _two_parent_merge_of_another_head(tmp_path: Path) -> str:
    """A merge whose first parent is the gated head and second is the orphan."""

    checkout = merge_pr_fixture.build(tmp_path)[0]
    return merge_pr_fixture.commit_merge(checkout, first=merge_pr_fixture.HEAD, second=merge_pr_fixture.ORPHAN_HEAD)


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


# --- #702: the gate tree that cannot bind the merge must refuse first --------


def test_a_history_less_tree_without_a_remote_refuses_before_the_merge(tmp_path) -> None:
    """Tonight's gate tree had no commits and no origin; the merge must not run."""

    result, log = merge_pr_fixture.run(tmp_path, historyless=True)

    assert result.returncode != 0
    assert "gate tree" in result.stderr
    assert "cannot resolve gated head" in result.stderr
    assert merge_pr_fixture.HEAD[:12] in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines()), log
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_history_less_tree_with_a_remote_writes_the_record(tmp_path) -> None:
    """A reachable origin carrying the merge commit is enough to bind it."""

    result, _ = merge_pr_fixture.run(tmp_path, historyless=True, with_remote=True)

    assert result.returncode == 0, result.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    body = str(posts[0]["body"])
    assert body.startswith("## Merge record - owner/repo#12")
    assert f"gated head: {merge_pr_fixture.HEAD}" in body
    assert (
        f"merge commit: {merge_pr_fixture.default_merge_sha(tmp_path)}" in body
    )


def test_a_reconstructed_record_does_not_suppress_the_scripted_one(tmp_path) -> None:
    """A hand-rebuilt record must not count as the script's own (#702 AC3)."""

    merge_pr_fixture.build(tmp_path)
    merge = merge_pr_fixture.default_merge_sha(tmp_path)
    reconstructed = (
        "## Merge record (reconstructed) - owner/repo#12\n\n"
        "Rebuilt by hand from the run log after the script refused; the merge "
        "had already landed.\n\n"
        f"gated head: {merge_pr_fixture.HEAD}\nmerge commit: {merge}\n\n"
        f"<!-- merge-record-reconstructed: owner/repo#12@{merge} -->\n"
    )
    (tmp_path / "comments.json").write_text(
        json.dumps([{"body": reconstructed}]), encoding="utf-8"
    )

    result, _ = merge_pr_fixture.run(tmp_path, extra_env=MERGED_RERUN)

    assert result.returncode == 0, result.stderr
    assert "already present" not in result.stdout
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    body = str(posts[0]["body"])
    assert body.startswith("## Merge record - owner/repo#12")
    assert f"<!-- merge-record: owner/repo#12@{merge} -->" in body


# --- #702 AC7/AC8: the endpoint's consent, and a complete first write --------


def test_a_blocked_merge_endpoint_refuses_and_a_clean_retry_merges(tmp_path) -> None:
    """`check-verdict` rc 0 is not consent; `mergeable_state` is (#702 AC7)."""

    seq = tmp_path / "mergeable.txt"
    seq.write_text("false\tblocked\ntrue\tclean\n", encoding="utf-8")
    env = {"GH_MERGEABLE_FILE": str(seq)}

    first, first_log = merge_pr_fixture.run(tmp_path, extra_env=env)

    assert first.returncode != 0
    assert "mergeable_state=blocked" in first.stderr
    assert not any(
        line.startswith("pr merge") for line in first_log.splitlines()
    ), first_log
    assert _posted(tmp_path / "posted.jsonl") == []

    second, _ = merge_pr_fixture.run(tmp_path, extra_env=env)

    assert second.returncode == 0, second.stderr
    assert len(_posted(tmp_path / "posted.jsonl")) == 1


def test_the_record_is_complete_in_one_write_including_the_size_exception(tmp_path) -> None:
    """Verdict id, cma status id, checker rc and the exception land with it (#702)."""

    exception = "Lead exception: 5 files — mkdocs.yml nav line required"
    result, _ = merge_pr_fixture.run(tmp_path, args=("--size-exception", exception))

    assert result.returncode == 0, result.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    body = str(posts[0]["body"])
    assert f"verdict: review 7001 at {merge_pr_fixture.HEAD}" in body
    assert "chief-merge-authorization: status 8001" in body
    assert "check-verdict rc: 0" in body
    assert f"lead size exception: {exception}" in body
    assert "security row: comment 7426738468 at" in body


def test_a_truncated_gated_head_refuses_the_record_with_no_comment(tmp_path) -> None:
    """`#701`'s 38-hex gated head must never reach a comment (#702 AC9)."""

    bad = "3eba931a58bcde1c23ac38dc01a6f32fc246fc"
    assert len(bad) == 38
    checks = merge_pr_fixture.default_check_runs(head=bad)

    result, _ = merge_pr_fixture.run(
        tmp_path, check_runs=checks, head=bad, extra_env={"GH_HEAD": bad}
    )

    assert result.returncode != 0
    assert "security row" in result.stderr
    assert bad in result.stderr
    assert "does not name" in result.stderr or "not 40 lowercase hex" in result.stderr
    assert _posted(tmp_path / "posted.jsonl") == []


def test_a_multiline_size_exception_cannot_forge_record_lines(tmp_path) -> None:
    """AC10: the exception is one line, so it cannot add a second row/head."""

    injected = "Lead exception: 5 files\nsecurity row: comment 9999 at " + "a" * 40
    result, _ = merge_pr_fixture.run(tmp_path, args=("--size-exception", injected))

    assert result.returncode == 0, result.stderr
    posts = _posted(tmp_path / "posted.jsonl")
    assert len(posts) == 1
    lines = str(posts[0]["body"]).splitlines()
    assert sum(line.startswith("gated head:") for line in lines) == 1
    assert sum(line.startswith("security row:") for line in lines) == 1
    assert any(line.startswith("lead size exception: ") for line in lines)


def test_the_not_required_sentinel_is_carried_verbatim(tmp_path) -> None:
    """AC12: sub-T2 needs no row; the sentinel must not be read as a binding row."""

    result, log = merge_pr_fixture.run(
        tmp_path, extra_env={"STUB_SECURITY_ROW": "security row: not required"}
    )

    assert result.returncode == 0, result.stderr
    assert any(line.startswith("pr merge") for line in log.splitlines()), log
    body = str(_posted(tmp_path / "posted.jsonl")[0]["body"])
    assert "security row: not required" in body


def test_a_mismatched_security_row_refuses_before_the_merge(tmp_path) -> None:
    """AC11: a row bound to another head must not be merged and discovered later."""

    other = "abcdef1234567890abcdef1234567890abcdef12"
    result, log = merge_pr_fixture.run(
        tmp_path,
        check_runs=merge_pr_fixture.default_check_runs(head=other),
        extra_env={"GH_HEAD": other},
    )

    assert result.returncode != 0
    assert "security row binds" in result.stderr
    assert other in result.stderr
    assert merge_pr_fixture.HEAD in result.stderr
    assert not any(line.startswith("pr merge") for line in log.splitlines()), log
    assert _posted(tmp_path / "posted.jsonl") == []
