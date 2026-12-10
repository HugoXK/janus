"""#559: the seat-chain audit names every broken link and prints what it checked.

Read-only, and it calls the merge path's own pieces: the record writer stays in
`scripts/merge-pr.sh`, the duplicate-PASS rule in
`review_gate.live_verdict_failure()`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import audit_seat_chain as audit  # noqa: E402

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
MERGE = "1234567890abcdef1234567890abcdef12345678"
OTHER = "9" * 40
DIGEST = "a" * 64


def _record(sha: str = MERGE) -> str:
    return (
        f"gated head: {HEAD}\nmerge commit: {sha}\nsecurity row: no blocker at {HEAD[:12]}\n"
        f"gate script a blob {'0' * 40} sha256 {DIGEST}\n<!-- merge-record: R#1@{sha} -->"
    )


def _claim(created: str, updated: str, login: str = "hugoxk", cid: int = 42) -> dict:
    return {
        "id": cid,
        "user": {"login": login},
        "created_at": created,
        "updated_at": updated,
        "body": f"claim: Janus Reviewer 1 at {HEAD}\nSeat-token-sha256: {DIGEST}",
    }


def _review(review_id: int, at: str) -> dict:
    return {"id": review_id, "state": "APPROVED", "commit_id": HEAD,
            "submitted_at": at, "user": {"login": "HugoXK-bot"}}


def test_a_bad_record_is_named():
    assert "no merge-record" in audit.audit_record("R", 1, MERGE, [])[2][0]
    found = " ".join(audit.audit_record("R", 1, MERGE, [{"id": 1, "body": _record(OTHER)}])[2])
    assert OTHER in found and MERGE in found
    rows = [{"id": 5, "body": _record()}, {"id": 6, "body": _record()}]
    assert "5, 6" in " ".join(audit.audit_record("R", 1, MERGE, rows)[2])
    assert audit.audit_record("R", 1, MERGE, [{"id": 7, "body": _record()}]) == (7, HEAD, [])


def test_an_edited_claim_is_named_and_a_clean_claim_passes():
    _rows, findings = audit.audit_claims(
        1, HEAD, [_claim("2026-12-08T10:00:00Z", "2026-12-08T10:05:00Z")]
    )
    assert len(findings) == 1
    assert all(part in findings[0] for part in ("42", "10:00:00Z", "10:05:00Z"))
    assert audit.audit_claims(1, HEAD, [_claim("a", "a")])[1] == []


def test_a_claim_shaped_comment_from_the_review_account_is_not_a_claim():
    assert audit.audit_claims(1, HEAD, [_claim("a", "a", login="HugoXK-bot")]) == ([], [])


def test_a_duplicate_pass_names_every_live_review():
    rows, findings = audit.audit_verdicts(
        1, HEAD, [_review(1, "2026-12-08T10:00:00Z"), _review(2, "2026-12-08T11:00:00Z")],
        ["risk:t2"],
    )
    assert rows == ["1@APPROVED", "2@APPROVED"]
    assert "review 1" in findings[0] and "review 2" in findings[0]


def _payloads(comments: list[dict]) -> dict:
    view = {"merge_commit_sha": MERGE, "merged_at": "2026-12-08T00:00:00Z",
            "head": {"sha": HEAD}, "labels": [{"name": "risk:t2"}]}
    return {"/pulls/1": view, "/issues/1/comments?per_page=100": comments,
            "/pulls/1/reviews?per_page=100": [_review(9, "2026-12-08T10:00:00Z")]}


def test_the_run_prints_the_chain_it_checked_and_exits_on_a_gap(monkeypatch, capsys):
    monkeypatch.setenv("GH_REPO", "R")
    monkeypatch.setattr(audit, "_get", lambda path: _payloads([{"id": 7, "body": _record()}])[path])
    assert audit.main(["1"]) == 0
    out = capsys.readouterr().out
    assert f"chain: pr #1 head {HEAD[:12]} merge {MERGE[:12]} record 7" in out
    assert "audit: 1 chain(s) checked, 0 finding(s)" in out

    monkeypatch.setattr(audit, "_get", lambda path: _payloads([])[path])
    assert audit.main(["1"]) == 1
    assert "finding: pr #1: merged at" in capsys.readouterr().out
