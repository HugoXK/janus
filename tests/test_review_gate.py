from __future__ import annotations

import hashlib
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
seat_token = review_gate.seat_token

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1111111111111111111111111111111111111111"
SEAT_TOKEN = bytes(range(16)).hex()
SEAT_HASH = hashlib.sha256(SEAT_TOKEN.encode()).hexdigest()


def _claim(head: str = HEAD) -> dict:
    # Claims come from the main account; the review account signs verdicts. The
    # sets must stay disjoint (Security block at f75928c), so this fixture cannot
    # use `HugoXK-bot`.
    return {
        "user": {"login": "HugoXK"},
        "body": f"claim: Janus Reviewer 1 at {head}\nSeat-token-sha256: {SEAT_HASH}\n",
        "created_at": "2026-11-28T23:00:00Z",
        "updated_at": "2026-11-28T23:00:00Z",
    }


def _publication(
    head: str = HEAD, token: str = SEAT_TOKEN, seat: str = "Janus Reviewer 1"
) -> dict:
    """The review account publishes the digest before the dispatcher claims it."""

    return {
        "user": {"login": "HugoXK-bot"},
        "body": (
            f"Seat digest for {seat} — this is not a claim.\n"
            f"Head {head}\n"
            f"Seat-token-sha256: {hashlib.sha256(token.encode()).hexdigest()}\n"
        ),
        "created_at": "2026-11-28T22:59:00Z",
    }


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
            return [_publication(), _claim(), *(comments or [])]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)


def _review(body: str, *, state: str = "APPROVED", login: str = "HugoXK-bot") -> dict:
    return {
        "user": {"login": login},
        "state": state,
        "body": f"{body}\nSeat-token: {SEAT_TOKEN}",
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
            {
                "user": {"login": "HugoXK-bot"},
                "body": f"Verdict: PASS at {HEAD}\nSeat-token: {SEAT_TOKEN}",
                # A comment verdict is timestamped too: the claim has to be
                # shown to precede it (#545), and the API always reports one.
                "created_at": "2026-11-29T00:00:00Z",
            }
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
                "body": f"Verdict: PASS at {HEAD}\nSeat-token: {SEAT_TOKEN}",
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
                "body": f"Verdict: PASS at {HEAD}\nSeat-token: {SEAT_TOKEN}",
                "created_at": "2026-11-29T00:10:00Z",
            }
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is True
    assert "comment" in detail


# --- the claim may sit past page one ---------------------------------------
#
# A claim the gate cannot see reads as "no seat" and refuses a real PASS. The
# old single-page read did exactly that once a PR had 100 comments, so the loop
# is pinned in both directions: found on page 2, and the named refusal when the
# claim is genuinely absent.


def _install_pages(monkeypatch, pages: dict[int, list[dict]], seen: list[str]) -> None:
    monkeypatch.setenv("GH_REPO", "HugoXK/janus")
    monkeypatch.setenv("PR", "15")
    monkeypatch.setenv("REVIEWER_LOGIN", "HugoXK-bot")

    def fake_api(path: str):
        if path == "/pulls/15":
            return {"user": {"login": "HugoXK"}, "head": {"sha": HEAD}}
        if path.startswith("/pulls/15/reviews"):
            return [_review(f"Verdict: PASS at {HEAD}")]
        if path.startswith("/issues/15/comments"):
            seen.append(path)
            return pages.get(int(path.rsplit("page=", 1)[1]), [])
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)


def _chatter(count: int) -> list[dict]:
    return [
        {
            "user": {"login": "HugoXK"},
            "body": f"chatter {n}",
            "created_at": "2026-11-28T22:00:00Z",
        }
        for n in range(count)
    ]


def test_a_claim_on_page_two_of_the_comments_is_found(monkeypatch) -> None:
    seen: list[str] = []
    _install_pages(monkeypatch, {1: _chatter(100), 2: [_publication(), _claim()]}, seen)

    ok, detail = review_gate.evaluate()

    assert ok is True, detail
    assert any("per_page=100&page=2" in path for path in seen), seen


def test_no_claim_anywhere_is_the_named_refusal_after_paging(monkeypatch) -> None:
    seen: list[str] = []
    _install_pages(monkeypatch, {1: _chatter(100), 2: []}, seen)

    ok, detail = review_gate.evaluate()

    assert ok is False
    assert "no claim comment for head" in detail
    assert any("per_page=100&page=2" in path for path in seen), seen


# --- no second security door ----------------------------------------------
#
# The one veto lives in `.github/scripts/merge_gate.py` (#193): structured
# `Security-block:`/`Security-clear:` statements, an explicit clearance
# allowlist, and every comment page read. This gate carried a prose-based veto
# of its own for one revision; the two disagreed in both directions — prose
# created blocks out of comments that denied one, and a block written under the
# shared `HugoXK` login was invisible here. The prose path was removed, and
# these tests pin the removal so it cannot come back by accident.


def _comment(
    body: str, *, login: str = "HugoXK-bot", created: str = "2026-11-29T00:00:00Z"
) -> dict:
    return {
        "user": {"login": login},
        "body": f"{body}\nSeat-token: {SEAT_TOKEN}",
        "created_at": created,
    }


@pytest.mark.parametrize(
    "body",
    [
        "security-block stands: the redaction at this head is unchanged",
        "Security-block: the redaction at this head is unchanged",
        "No security-block is open on this head.",
        "security-block cleared at this head",
    ],
)
def test_a_security_comment_never_decides_this_gate(monkeypatch, body: str) -> None:
    _install(
        monkeypatch,
        comments=[_comment(body), _comment(f"Verdict: PASS at {HEAD}")],
    )
    ok, detail = review_gate.evaluate()
    assert ok is True, detail
    assert "security-block" not in detail


def test_this_gate_no_longer_owns_a_veto() -> None:
    """The single door is the structured one in `merge_gate.py`."""

    assert not hasattr(review_gate, "security_veto")
    assert not hasattr(review_gate, "_lifts_veto")


# --- a claim posted after the verdict does not bind it (#545) --------------
#
# `review_gate` used to pass `(login, body)` pairs, so the issue-comment API's
# `created_at` never reached `seat_token.verify()`. The fixture claim is stamped
# `2026-11-28T23:00:00Z`; each verdict below is placed relative to that.

_LATE = "2026-11-28T23:00:01Z"
_SAME = "2026-11-28T23:00:00Z"
_EARLY = "2026-11-28T22:59:59Z"
PASS_LINE = f"Verdict: PASS at {HEAD}"


def _review_raw(body: str, *, submitted_at: str) -> dict:
    """An APPROVED review at a chosen instant, with its seat token attached."""

    return {
        "user": {"login": "HugoXK-bot"},
        "state": "APPROVED",
        "body": f"{body}\nSeat-token: {SEAT_TOKEN}",
        "commit_id": HEAD,
        "submitted_at": submitted_at,
    }


def _late_claim(created_at: str | None) -> dict:
    """A second claim comment for the same token and head, at a chosen time."""

    row: dict = {
        "user": {"login": "HugoXK"},
        "body": f"claim: Janus Reviewer 1 at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n",
    }
    if created_at is not None:
        row["created_at"] = created_at
        row["updated_at"] = created_at
    return row


def test_a_claim_after_the_verdict_refuses_the_pass(monkeypatch) -> None:
    # The fixture claim ties the verdict; the second claim for the same token and
    # head arrives a second later and is the one refused.
    _install(
        monkeypatch,
        reviews=[_review_raw(PASS_LINE, submitted_at=_SAME)],
        comments=[_late_claim(_LATE)],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "after the verdict" in detail, detail
    assert _LATE in detail and _SAME in detail, detail


def test_a_claim_in_the_same_second_as_the_verdict_binds(monkeypatch) -> None:
    _install(monkeypatch, reviews=[_review_raw(PASS_LINE, submitted_at=_SAME)])
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_a_claim_before_the_verdict_binds(monkeypatch) -> None:
    _install(monkeypatch, reviews=[_review_raw(PASS_LINE, submitted_at=_LATE)])
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_a_timestampless_claim_from_a_login_is_refused(monkeypatch) -> None:
    _install(
        monkeypatch,
        reviews=[_review_raw(PASS_LINE, submitted_at=_LATE)],
        comments=[_late_claim(None)],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "no created_at" in detail, detail


def test_the_operator_bare_body_path_still_binds() -> None:
    body = (
        f"claim: Janus Reviewer 1 at {HEAD}\n"
        f"Seat-token-sha256: {hashlib.sha256(SEAT_TOKEN.encode()).hexdigest()}"
    )
    seat, detail = seat_token.verify(
        [body], f"Verdict: PASS at {HEAD}\nSeat-token: {SEAT_TOKEN}", HEAD
    )
    assert seat == "Janus Reviewer 1", detail


def test_a_draft_review_does_not_shadow_a_submitted_pass(monkeypatch) -> None:
    """#554: a PENDING review sorts on `created_at`, so it can sit ahead of the
    submitted PASS it was drafted after; reading it as a verdict refuses a gate
    that should pass."""

    _install(
        monkeypatch,
        reviews=[
            {**_review(f"Verdict: PASS at {HEAD}"), "id": 1},
            {
                **_review(f"Verdict: PASS at {HEAD}", state="PENDING"),
                "id": 2,
                "submitted_at": None,
                "created_at": "2026-11-30T00:00:00Z",
            },
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_drafts_are_named_when_no_verdict_is_found(monkeypatch) -> None:
    """The refusal has to name the action: `submit the draft`, not `re-post`."""

    _install(
        monkeypatch,
        reviews=[
            {
                **_review(f"Verdict: PASS at {HEAD}", state="PENDING"),
                "id": 77,
                "submitted_at": None,
                "created_at": "2026-11-30T00:00:00Z",
            }
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "#77" in detail
    assert "drafts" in detail
    assert "submitted_at: null" in detail
    assert "submit it" in detail


def _install_seats(
    monkeypatch,
    *,
    labels: list[str],
    tokens: list[str],
    extra_reviews: list[dict] | None = None,
) -> None:
    """A head with *tokens* claimed by seats and PASSed, one verdict per token."""

    monkeypatch.setenv("GH_REPO", "HugoXK/janus")
    monkeypatch.setenv("PR", "15")
    monkeypatch.setenv("REVIEWER_LOGIN", "HugoXK-bot")
    publications = [
        _publication(token=token, seat=f"Janus Reviewer {index + 1}")
        for index, token in enumerate(tokens)
    ]
    claims = [
        *publications,
        *[
            {
                "user": {"login": "HugoXK"},
                "body": (
                    f"claim: Janus Reviewer {index + 1} at {HEAD}\n"
                    f"Seat-token-sha256: {hashlib.sha256(token.encode()).hexdigest()}\n"
                ),
                "created_at": "2026-11-28T23:00:00Z",
                "updated_at": "2026-11-28T23:00:00Z",
            }
            for index, token in enumerate(tokens)
        ],
    ]
    reviews = [
        {
            "user": {"login": "HugoXK-bot"},
            "state": "APPROVED",
            "body": f"Verdict: PASS at {HEAD}\nSeat-token: {token}",
            "commit_id": HEAD,
            "submitted_at": f"2026-11-29T00:00:0{index + 1}Z",
            "id": 100 + index,
        }
        for index, token in enumerate(tokens)
    ]
    reviews.extend(extra_reviews or [])

    def fake_api(path: str):
        if path == "/pulls/15":
            return {
                "user": {"login": "HugoXK"},
                "head": {"sha": HEAD},
                "labels": [{"name": name} for name in labels],
            }
        if path.startswith("/pulls/15/reviews"):
            return reviews
        if path.startswith("/issues/15/comments"):
            return claims
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)


SEAT_A = bytes([1] * 16).hex()
SEAT_B = bytes([2] * 16).hex()


def test_a_t3_head_with_one_seat_is_refused(monkeypatch) -> None:
    """#556: T3 is the only tier whose count was enforced solely by merge-pr.sh."""

    _install_seats(monkeypatch, labels=["risk:T3"], tokens=[SEAT_A])
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "risk:t3 needs 2 seats" in detail
    assert "found Janus Reviewer 1" in detail
    assert "second seat must claim" in detail


def test_a_t3_head_with_two_seats_passes(monkeypatch) -> None:
    _install_seats(monkeypatch, labels=["risk:T3"], tokens=[SEAT_A, SEAT_B])
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_a_t2_head_with_one_seat_still_passes(monkeypatch) -> None:
    """Pins `#555`'s path: T2 and T1 ask for one seat, not two."""

    _install_seats(monkeypatch, labels=["risk:T2"], tokens=[SEAT_A])
    ok, detail = review_gate.evaluate()
    assert ok is True, detail


def test_a_dismissed_pass_does_not_mask_the_missing_seat(monkeypatch) -> None:
    """#875: a dismissed object is not a verdict, so its token cannot be the reason.

    janus#852: the newest review at the head was a dismissed ghost whose body
    still carried a stale token. `seat_token.verify` refused that body and its
    digest became the gate's failure, hiding the one-seat-short T3 refusal that
    was the actual state of the head.
    """

    stale = bytes([9] * 16).hex()
    _install_seats(
        monkeypatch,
        labels=["risk:t3"],
        tokens=[SEAT_A],
        extra_reviews=[
            {
                "user": {"login": "HugoXK-bot"},
                "state": "DISMISSED",
                "body": f"Verdict: PASS at {HEAD}\nSeat-token: {stale}",
                "commit_id": HEAD,
                "submitted_at": "2026-11-29T00:00:09Z",
                "id": 901,
            }
        ],
    )
    ok, detail = review_gate.evaluate()
    assert ok is False
    assert "risk:t3 needs 2 seats" in detail
    assert "found Janus Reviewer 1" in detail
    assert hashlib.sha256(stale.encode()).hexdigest()[:8] not in detail


def test_the_gate_and_the_merge_script_agree_on_the_seat_count() -> None:
    """One table, two callers: the same labels must give the same number."""

    spec = importlib.util.spec_from_file_location(
        "check_verdict", ROOT / "scripts" / "check-verdict.py"
    )
    assert spec is not None and spec.loader is not None
    check_verdict = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_verdict)
    for labels in ([], ["risk:T1"], ["risk:T2"], ["risk:T3"], ["risk:T3", "risk:T1"]):
        assert check_verdict.seats_required(labels) == seat_token.seats_required(labels)


# --- a page cap must refuse, not read as "no verdict" -----------------------
#
# GitHub returns comments and reviews oldest-first, so the rows a cap drops are
# the newest ones: a newer REQUEST_CHANGES or the latest verdict comment. The
# cap probe (`_pages`) requests cap+1 pages explicitly; a full cap followed by
# an empty probe page is complete, a non-empty probe page refuses.


def test_pages_probes_the_page_after_a_full_cap_and_refuses() -> None:
    calls: list[str] = []

    def api(path: str):
        calls.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return [{"id": page * 100 + index} for index in range(100)] if page <= 3 else []

    with pytest.raises(
        review_gate.PaginationCapError,
        match="pagination cap exceeded; the complete list was not read",
    ):
        review_gate._pages(api, "/pulls/15/reviews", cap=2)
    assert any("page=3" in path for path in calls), calls


def test_pages_accepts_a_full_cap_when_the_probe_page_is_empty() -> None:
    calls: list[str] = []

    def api(path: str):
        calls.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return [{"id": index} for index in range(100)] if page <= 2 else []

    rows = review_gate._pages(api, "/pulls/15/reviews", cap=2)

    assert len(rows) == 200
    assert any("page=3" in path for path in calls), calls


def test_a_request_changes_review_on_page_two_beats_a_page_one_pass(monkeypatch) -> None:
    older_pass = _review(f"Verdict: PASS at {HEAD}")
    older_pass["submitted_at"] = "2026-11-29T00:00:00Z"
    older_pass["id"] = 1
    newer_changes = {
        "user": {"login": "HugoXK-bot"},
        "state": "CHANGES_REQUESTED",
        "body": f"Verdict: REQUEST_CHANGES at {HEAD}",
        "commit_id": HEAD,
        "submitted_at": "2026-11-29T00:00:09Z",
        "id": 500,
    }
    filler = [
        {
            "user": {"login": "someone-else"},
            "state": "COMMENTED",
            "body": f"review chatter {index}",
            "commit_id": HEAD,
            "submitted_at": "2026-11-29T00:00:01Z",
            "id": 100 + index,
        }
        for index in range(99)
    ]
    pages = {1: [*filler, older_pass], 2: [newer_changes]}
    seen: list[str] = []
    monkeypatch.setenv("GH_REPO", "HugoXK/janus")
    monkeypatch.setenv("PR", "15")
    monkeypatch.setenv("REVIEWER_LOGIN", "HugoXK-bot")

    def fake_api(path: str):
        if path == "/pulls/15":
            return {"user": {"login": "HugoXK"}, "head": {"sha": HEAD}}
        if path.startswith("/pulls/15/reviews"):
            seen.append(path)
            return pages.get(int(path.rsplit("page=", 1)[1]), [])
        if path.startswith("/issues/15/comments"):
            return [_publication(), _claim()]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)

    ok, detail = review_gate.evaluate()

    assert ok is False
    assert "REQUEST_CHANGES" in detail
    assert any("reviews?per_page=100&page=2" in path for path in seen), seen


def test_a_verdict_comment_after_the_tenth_page_is_refused_not_shadowed(
    monkeypatch,
) -> None:
    seen: list[str] = []
    pages = {page: _chatter(100) for page in range(1, 12)}
    pages[11] = [_comment(f"Verdict: REQUEST_CHANGES at {HEAD}")]
    _install_pages(monkeypatch, pages, seen)

    ok, detail = review_gate.evaluate()

    assert ok is False
    assert "pagination cap exceeded; the complete list was not read" in detail
    assert any("per_page=100&page=11" in path for path in seen), seen
