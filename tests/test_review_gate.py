from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "review_gate", ROOT / ".github" / "scripts" / "review_gate.py"
)
assert SPEC is not None and SPEC.loader is not None
review_gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review_gate)

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1111111111111111111111111111111111111111"


def _install(monkeypatch, *, author: str = "HugoXK", reviews=None, comments=None) -> None:
    monkeypatch.setenv("GH_REPO", "HugoXK/janus")
    monkeypatch.setenv("PR", "15")
    monkeypatch.setenv("REVIEWER_LOGIN", "HugoXK-bot")

    def fake_api(path: str):
        if path == "/pulls/15":
            return {"user": {"login": author}, "head": {"sha": HEAD}}
        if path.startswith("/pulls/15/reviews"):
            return reviews or []
        if path.startswith("/issues/15/comments"):
            return comments or []
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)


def _review(body: str, *, state: str = "APPROVED", login: str = "HugoXK-bot") -> dict:
    return {
        "user": {"login": login},
        "state": state,
        "body": body,
        "commit_id": HEAD,
        "submitted_at": "2026-11-29T00:00:00Z",
    }


# --- the adjacency matrix -------------------------------------------------


def test_full_head_after_verdict_binds_green() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS at {HEAD}", HEAD) == "PASS"


def test_bold_full_head_binds_green() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS at **{HEAD}**", HEAD) == "PASS"


def test_backticked_full_head_binds_green() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS at `{HEAD}`", HEAD) == "PASS"


def test_at_sign_full_head_binds_green() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS @ {HEAD}", HEAD) == "PASS"


def test_short_prefix_is_red() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS at {HEAD[:7]} head {HEAD}", HEAD) is None


def test_39_hex_prefix_is_red() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS at {HEAD[:39]} head {HEAD}", HEAD) is None


def test_old_full_sha_is_red() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS at {OLD} head {HEAD}", HEAD) is None


def test_sha_on_following_line_is_red() -> None:
    assert review_gate.bound_verdict(f"Verdict: PASS\nhead {HEAD}", HEAD) is None


def test_no_sha_at_all_is_red() -> None:
    assert review_gate.bound_verdict("Verdict: PASS", HEAD) is None


def test_fenced_verdict_is_ignored() -> None:
    body = f"```\nVerdict: PASS at {HEAD}\n```"
    assert review_gate.bound_verdict(body, HEAD) is None


def test_quoted_verdict_is_ignored() -> None:
    assert review_gate.bound_verdict(f"> Verdict: PASS at {HEAD}", HEAD) is None


def test_old_pass_quoted_in_prose_with_current_head_is_red() -> None:
    body = (
        f"Earlier I wrote:\n\n> Verdict: PASS at {OLD}\n\n"
        f"Current head is {HEAD}, please re-review.\n"
    )
    assert review_gate.bound_verdict(body, HEAD) is None


def test_request_changes_binds_but_blocks(monkeypatch) -> None:
    _install(monkeypatch, reviews=[_review(f"Verdict: REQUEST_CHANGES at {HEAD}")])
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "REQUEST_CHANGES" in detail


# --- end to end through evaluate() ----------------------------------------


def test_approval_requires_a_bound_verdict_not_commit_id(monkeypatch) -> None:
    _install(
        monkeypatch,
        reviews=[_review(f"Verdict: PASS at {HEAD}", state="APPROVED")],
    )
    assert review_gate.evaluate()[0] is True

    # commit_id equal to HEAD is no longer evidence: the body names an old sha.
    _install(monkeypatch, reviews=[_review(f"Verdict: PASS at {OLD}")])
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "full head SHA" in detail


def test_bare_approval_without_verdict_no_longer_passes(monkeypatch) -> None:
    _install(monkeypatch, reviews=[_review("LGTM")])
    assert review_gate.evaluate()[0] is False


def test_pass_comment_must_be_a_bound_verdict(monkeypatch) -> None:
    _install(
        monkeypatch,
        comments=[
            {"user": {"login": "HugoXK-bot"}, "body": f"Verdict: PASS at {HEAD}"}
        ],
    )
    assert review_gate.evaluate()[0] is True

    # The old rule accepted any body containing the 7-char prefix.
    _install(
        monkeypatch,
        comments=[
            {"user": {"login": "HugoXK-bot"}, "body": f"PASS {HEAD[:7]}"}
        ],
    )
    assert review_gate.evaluate()[0] is False


def test_author_cannot_review_their_own_pr(monkeypatch) -> None:
    _install(monkeypatch, author="HugoXK-bot")
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "separate" in detail


# --- the real incident, as a regression pair ------------------------------


@pytest.mark.parametrize(
    ("body", "head", "expected"),
    [
        # janus #186 review 6100800073: body names the pre-push head, while
        # GitHub re-attached commit_id to 82f2f83d. Must not bind.
        (
            "Verdict: PASS at 5e2462a9be80597b503e560954bd508179bb6dcb\n\n"
            "Written-by: HugoXK-bot\n",
            "82f2f83d15a5c20592bbdac2f71983f67f6854be",
            None,
        ),
        # janus #186 review 6100810865: the fresh read at the merged head.
        (
            "Verdict: PASS at 82f2f83d15a5c20592bbdac2f71983f67f6854be\n\n"
            "Written-by: HugoXK-bot\n",
            "82f2f83d15a5c20592bbdac2f71983f67f6854be",
            "PASS",
        ),
    ],
)
def test_186_incident_pair(body: str, head: str, expected: str | None) -> None:
    assert review_gate.bound_verdict(body, head) == expected


def test_newer_request_changes_comment_overrides_older_pass(monkeypatch) -> None:
    """The API returns comments oldest-first; ordering must not decide the verdict."""

    _install(
        monkeypatch,
        comments=[
            {
                "user": {"login": "HugoXK-bot"},
                "body": f"Verdict: PASS at {HEAD}",
                "created_at": "2026-11-29T00:00:00Z",
            },
            {
                "user": {"login": "HugoXK-bot"},
                "body": f"Verdict: REQUEST_CHANGES at {HEAD}",
                "created_at": "2026-11-29T00:10:00Z",
            },
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "REQUEST_CHANGES" in detail


def test_single_pass_comment_at_head_is_still_green(monkeypatch) -> None:
    """The ordering fix must not become "reject every comment"."""

    _install(
        monkeypatch,
        comments=[
            {
                "user": {"login": "HugoXK-bot"},
                "body": f"Verdict: PASS at {HEAD}",
                "created_at": "2026-11-29T00:10:00Z",
            }
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is True
    assert "comment" in detail


# --- the security-block veto ---------------------------------------------


def _comment(body: str, *, login: str = "HugoXK-bot", created: str = "2026-11-29T00:00:00Z") -> dict:
    return {
        "user": {"login": login},
        "body": body,
        "created_at": created,
    }


def test_open_security_block_vetoes_a_bound_pass(monkeypatch) -> None:
    _install(
        monkeypatch,
        comments=[
            _comment(f"Verdict: PASS at {HEAD}"),
            _comment("security-block stands: the redaction at this head is unchanged"),
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False, detail
    assert "security-block" in detail


def test_security_block_vetoes_an_approved_review_too(monkeypatch) -> None:
    _install(
        monkeypatch,
        reviews=[_review(f"Verdict: PASS at {HEAD}")],
        comments=[_comment("security-block stands at this head")],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False, detail
    assert "security-block" in detail


def test_cleared_security_block_lifts_the_veto(monkeypatch) -> None:
    _install(
        monkeypatch,
        comments=[
            _comment("security-block stands at this head", created="2026-11-29T00:00:00Z"),
            _comment("security-block cleared at this head", created="2026-11-29T01:00:00Z"),
            _comment(f"Verdict: PASS at {HEAD}", created="2026-11-29T02:00:00Z"),
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_author_cannot_lift_their_own_security_block(monkeypatch) -> None:
    _install(
        monkeypatch,
        comments=[
            _comment("security-block cleared at this head", login="HugoXK", created="2026-11-29T01:00:00Z"),
            _comment(f"Verdict: PASS at {HEAD}", created="2026-11-29T02:00:00Z"),
        ],
    )
    ok, detail = review_gate.evaluate()
    # The author's clearing line never counts, so no veto exists, but the PASS is
    # still the reviewer's and binds — the protection is that the author cannot
    # silence a veto that someone else raised.
    assert ok is True, detail

    _install(
        monkeypatch,
        comments=[
            _comment("security-block stands at this head", login="HugoXK-bot", created="2026-11-29T01:00:00Z"),
            _comment("security-block cleared at this head", login="HugoXK", created="2026-11-29T02:00:00Z"),
            _comment(f"Verdict: PASS at {HEAD}", created="2026-11-29T03:00:00Z"),
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False, detail
    assert "security-block" in detail


def test_prose_mention_of_security_block_does_not_veto(monkeypatch) -> None:
    # A reviewer commenting *about* the veto (inline code, quotes, fences) must
    # not trip it; only a real statement of an open block does.
    _install(
        monkeypatch,
        comments=[
            _comment(f"Verdict: PASS at {HEAD}"),
            _comment("The new `security-block` check in review_gate.py looks right."),
            _comment("> security-block\n\nquoted from elsewhere, not a live veto"),
            _comment("```\nsecurity-block\n```\nfenced example"),
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_negated_clearance_does_not_lift_the_veto(monkeypatch) -> None:
    for line in (
        "security-block is NOT cleared",
        "security-block stands; it is not cleared",
        "security-block cannot be cleared until the redaction is value-level",
    ):
        _install(
            monkeypatch,
            comments=[_comment(line), _comment(f"Verdict: PASS at {HEAD}")],
        )
        ok, detail = review_gate.evaluate()
        assert ok is False, f"{line!r} lifted the veto: {detail}"
        assert "security-block" in detail
