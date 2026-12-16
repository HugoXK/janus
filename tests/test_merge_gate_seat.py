"""#399: an accepted verdict must prove the reviewer seat that claimed the head.

`Written-by:` is a human label, not an authorization. On `#393` a non-seat
writer produced an approved review signed `HugoXK-bot` at a live head and the
gate could not tell it from a seat. The fix is a token whose sha256 the seat
dispatcher published in the PR's claim comment:

    claim: <seat> at <40-hex head>
    Seat-token-sha256: <64 hex>

    Seat-token: <32 hex>          # exactly one bare line, in the verdict

Every refusal below is a named message, and none of them is green. The parser
lives in `.github/scripts/seat_token.py`; `review_gate.evaluate()` (and therefore
`merge_gate.py` and the merge-gate workflow) and the operator's shell check are
callers of that one implementation.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import review_gate  # noqa: E402
import seat_token  # noqa: E402

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1111111111111111111111111111111111111111"
SEAT_TOKEN = bytes(range(16)).hex()
SEAT_HASH = hashlib.sha256(SEAT_TOKEN.encode()).hexdigest()
OTHER_TOKEN = bytes(range(16, 32)).hex()
OTHER_HASH = hashlib.sha256(OTHER_TOKEN.encode()).hexdigest()


DISPATCHER = "HugoXK"
# The account that signs verdicts. Deliberately not a dispatcher: a seat that
# could mint its own claim would make the token prove nothing.
REVIEW_ACCOUNT = "HugoXK-bot"


def _claim(
    *,
    head: str = HEAD,
    seat: str = "Janus Reviewer 1",
    token_hash: str = SEAT_HASH,
    login: str = DISPATCHER,
) -> dict:
    return {
        "user": {"login": login},
        "body": (
            f"claim: {seat} at {head}\n"
            f"Seat-token-sha256: {token_hash}\n"
        ),
        "created_at": "2026-12-04T00:00:00Z",
        "updated_at": "2026-12-04T00:00:00Z",
    }


def _published(
    *,
    head: str = HEAD,
    token_hash: str = SEAT_HASH,
    seat: str = "Janus Reviewer 1",
) -> dict:
    """The review account's publication of *token_hash* for *head* (#656)."""

    return {
        "user": {"login": REVIEW_ACCOUNT},
        "body": (
            f"Seat digest for {seat} — this is not a claim and binds "
            f"nothing.\nHead {head}\nSeat-token-sha256: {token_hash}\n"
        ),
        "created_at": "2026-12-04T00:30:00Z",
    }


def _review(body: str, *, stamp: str = "2026-12-04T01:00:00Z") -> dict:
    return {
        "user": {"login": "HugoXK-bot"},
        "state": "APPROVED",
        "body": body,
        "commit_id": HEAD,
        "submitted_at": stamp,
    }


def _pass(*, token: str | None = SEAT_TOKEN, written_by: str | None = None) -> str:
    body = f"Verdict: PASS at {HEAD}\n\n"
    if token is not None:
        body += f"Seat-token: {token}\n"
    if written_by is not None:
        body += f"Written-by: {written_by}\n"
    return body


def _install(monkeypatch, *, reviews=(), comments=()) -> None:
    monkeypatch.setenv("GH_REPO", "HugoXK/janus")
    monkeypatch.setenv("PR", "15")
    monkeypatch.setenv("REVIEWER_LOGIN", "HugoXK-bot")

    def fake_api(path: str):
        route = path.split("?")[0]
        if route == "/pulls/15":
            return {"user": {"login": "HugoXK"}, "head": {"sha": HEAD}}
        if route.startswith("/pulls/15/reviews"):
            return list(reviews)
        if route.startswith("/issues/15/comments"):
            return list(comments)
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(review_gate, "_api", fake_api)


def _evaluate(monkeypatch, *, reviews, comments) -> tuple[bool, str]:
    # A verdict needs a claim and the review account's publication behind it;
    # every refusal below still supplies both unless it is testing the absence.
    _install(monkeypatch, reviews=reviews, comments=[*comments, _published()])
    return review_gate.evaluate()


# --- the positive control -------------------------------------------------


def test_a_matching_claim_and_token_are_green(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_claim()]
    )

    assert ok is True, detail
    assert "seat: PASS bound to Janus Reviewer 1" in detail


def test_the_same_seat_and_token_on_a_second_comment_still_is_one_claim(monkeypatch) -> None:
    # Re-posting the same claim is not a second token: the hash is identical.
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_claim(), _claim()]
    )

    assert ok is True, detail


# --- the #393 shape -------------------------------------------------------


def test_the_393_shape_rejects_the_verdict_signed_only_by_account(monkeypatch) -> None:
    unbound = _review(
        _pass(token=None, written_by="HugoXK-bot"), stamp="2026-12-04T02:00:00Z"
    )
    bound = _review(_pass(), stamp="2026-12-04T01:00:00Z")

    ok, detail = _evaluate(monkeypatch, reviews=[bound, unbound], comments=[_claim()])

    assert ok is False
    assert "not a reviewer seat" in detail
    assert "HugoXK-bot" in detail


# --- every named refusal --------------------------------------------------


def test_a_pass_without_a_token_is_refused(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass(token=None))], comments=[_claim()]
    )

    assert ok is False
    assert "no bare `Seat-token:` line" in detail


def test_a_hash_mismatch_is_refused(monkeypatch) -> None:
    other = hashlib.sha256(b"not-the-token").hexdigest()
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_claim(token_hash=other)]
    )

    assert ok is False
    assert "does not match the claim's Seat-token-sha256" in detail


def test_a_token_issued_for_an_older_head_is_void(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_claim(head=OLD)]
    )

    assert ok is False
    assert "void when the head moves" in detail
    assert OLD in detail and HEAD in detail


def test_a_second_token_for_the_same_seat_and_head_is_refused(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(), _claim(token_hash=OTHER_HASH)],
    )

    assert ok is False
    assert "second token for the same seat and head is refused" in detail


def test_a_token_claimed_by_two_seats_is_refused(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(), _claim(seat="Janus Reviewer 2")],
    )

    assert ok is False
    assert "one token belongs to one seat" in detail


def test_a_malformed_token_is_refused_with_its_shape(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass(token="short"))], comments=[_claim()]
    )

    assert ok is False
    assert "must be 32 hex characters" in detail


def test_two_bare_token_lines_are_refused(monkeypatch) -> None:
    body = f"Verdict: PASS at {HEAD}\nSeat-token: {SEAT_TOKEN}\nSeat-token: {OTHER_TOKEN}\n"
    ok, detail = _evaluate(monkeypatch, reviews=[_review(body)], comments=[_claim()])

    assert ok is False
    assert "2 `Seat-token:` lines" in detail


def test_no_claim_at_this_head_is_refused(monkeypatch) -> None:
    ok, detail = _evaluate(monkeypatch, reviews=[_review(_pass())], comments=[])

    assert ok is False
    assert "no claim comment for head" in detail
    # The refusal says what to post, not only that something is missing. The
    # digest is the sha256 of the bare token line, which is what the operator
    # had to derive by hand on #458 and #479.
    assert f"Seat-token-sha256: {SEAT_HASH}" in detail
    assert "bare token line" in detail


def test_a_token_bound_to_an_older_head_says_which_head(monkeypatch) -> None:
    """A claim for the same token at a moved head is not "no claim at all"."""

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_claim(head=OLD)]
    )

    assert ok is False
    assert f"token was issued for {OLD}, not the current head {HEAD}" in detail


def test_claims_for_another_token_are_named_with_their_head(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(head=OLD, token_hash=OTHER_HASH)],
    )

    assert ok is False
    assert f"claims exist at {OLD[:7]}, not here" in detail
    assert f"Seat-token-sha256: {SEAT_HASH}" in detail


def test_a_mismatched_claim_shows_both_digests(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(token_hash=OTHER_HASH)],
    )

    assert ok is False
    assert SEAT_HASH in detail
    assert OTHER_HASH in detail


# --- #703: an unattributed claim must not open the publication fence -----


def test_one_unattributed_claim_does_not_exempt_the_head() -> None:
    """A single author-less row must not disable publication for the head.

    The operator's local file is the only author-less path, and it passes bare
    bodies. Mixing one with an attributed claim is not that path, so the digest
    still needs a publication from the review account. Before the fix the
    ``any(author is None)`` exemption returned success for this list even
    though no one had published ``SEAT_HASH``.
    """

    bare = _claim()["body"]
    seat, detail = seat_token.verify(
        [bare, _claim()],
        _pass(),
        HEAD,
        verdict_at="2026-12-04T01:00:00Z",
    )

    assert seat is None
    assert HEAD in detail
    assert SEAT_HASH in detail
    assert "has no publication from the review account" in detail


def test_an_unattributed_row_does_not_refuse_a_published_digest() -> None:
    """The same fence is not over-tightened: a real publication still binds."""

    seat, detail = seat_token.verify(
        [_claim()["body"], _claim(), _published()],
        _pass(),
        HEAD,
        verdict_at="2026-12-04T01:00:00Z",
    )

    assert seat == "Janus Reviewer 1", detail


def test_the_operator_bare_body_path_is_exempt_without_publication() -> None:
    """AC4: the all-bare local-file shape keeps binding with no publication."""

    seat, detail = seat_token.verify(
        [_claim()["body"]], _pass(), HEAD, verdict_at="2026-12-04T01:00:00Z"
    )

    assert seat == "Janus Reviewer 1", detail


def test_a_ghost_api_row_is_not_a_claim_at_all() -> None:
    """A deleted account's API row has no login, so it never enters ``at_head``."""

    ghost = {"body": _claim()["body"], "created_at": "2026-12-04T00:00:00Z"}
    seat, detail = seat_token.verify(
        [_claim(), ghost], _pass(), HEAD, verdict_at="2026-12-04T01:00:00Z"
    )

    assert seat is None
    assert SEAT_HASH in detail
    assert "has no publication from the review account" in detail


# --- fenced copies are examples, never evidence ---------------------------


def test_a_fenced_quoted_token_does_not_shadow_the_real_line(monkeypatch) -> None:
    body = (
        f"Verdict: PASS at {HEAD}\n\n"
        "For example, an earlier verdict carried:\n"
        "```\n"
        f"Seat-token: {OTHER_TOKEN}\n"
        "```\n\n"
        f"Seat-token: {SEAT_TOKEN}\n"
    )

    ok, detail = _evaluate(monkeypatch, reviews=[_review(body)], comments=[_claim()])

    assert ok is True, detail


def test_a_token_only_inside_a_fence_is_not_evidence(monkeypatch) -> None:
    body = f"Verdict: PASS at {HEAD}\n\n```\nSeat-token: {SEAT_TOKEN}\n```\n"

    ok, detail = _evaluate(monkeypatch, reviews=[_review(body)], comments=[_claim()])

    assert ok is False
    assert "no bare `Seat-token:` line" in detail


# --- the claim side -------------------------------------------------------


def _legacy_claim(*, login: str = DISPATCHER, seat: str = "Janus Reviewer 1") -> dict:
    """A pre-protocol claim: `claim:` line, no `Seat-token-sha256:` line."""

    return {
        "user": {"login": login},
        "body": f"claim: {seat} at {HEAD}\n",
        "created_at": "2026-12-04T00:00:00Z",
        "updated_at": "2026-12-04T00:00:00Z",
    }


def test_a_legacy_claim_does_not_refuse_a_valid_verdict(monkeypatch) -> None:
    # Case B: the pre-protocol claim comments already sitting on PRs (#410's
    # 7403703902) cannot be deleted, so they must not poison a PR forever.
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(), _legacy_claim()],
    )

    assert ok is True, detail
    assert "seat: PASS bound to Janus Reviewer 1" in detail


def test_a_legacy_claim_alone_still_refuses_and_says_so(monkeypatch) -> None:
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_legacy_claim()]
    )

    assert ok is False
    assert "no claim comment for head" in detail
    assert "carried no `Seat-token-sha256:` line and were ignored" in detail


def test_a_stranger_claim_shaped_comment_cannot_refuse_the_pr(monkeypatch) -> None:
    # Case D: on a public PR any account can post this line. It is not evidence
    # and it is not a veto, so the real seat's verdict still passes.
    stranger = _legacy_claim(login="some-passer-by", seat="some passer-by")

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[stranger, _claim()]
    )

    assert ok is True, detail
    assert "seat: PASS bound to Janus Reviewer 1" in detail


def test_a_stranger_cannot_claim_a_seat_even_with_a_hash(monkeypatch) -> None:
    stranger = {
        "user": {"login": "some-passer-by"},
        "body": f"claim: Janus Reviewer 1 at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n",
    }

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[stranger]
    )

    assert ok is False, detail
    assert "no claim comment for head" in detail


def test_a_dispatcher_claim_with_a_malformed_hash_is_refused(monkeypatch) -> None:
    claim = {
        "user": {"login": DISPATCHER},
        "body": f"claim: Janus Reviewer 1 at {HEAD}\nSeat-token-sha256: {SEAT_HASH[:-1]}\n",
    }

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[claim]
    )

    assert ok is False
    assert "is not 64 hex characters" in detail


def test_a_hash_without_a_leading_claim_line_is_refused(monkeypatch) -> None:
    claim = {
        "user": {"login": DISPATCHER},
        "body": f"Seat-token-sha256: {SEAT_HASH}\n",
    }

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[claim]
    )

    assert ok is False
    assert "no leading" in detail


def test_a_claim_seat_must_be_a_reviewer_label(monkeypatch) -> None:
    claim, error = seat_token.parse_claim(
        f"claim: @@@ at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n"
    )

    assert claim is None
    assert error is not None and "not a reviewer seat label" in error


@pytest.mark.parametrize("label", ["hugoxk", "HugoXK", "hugoxk-bot"])
def test_a_claim_seat_cannot_be_an_account_login(label: str) -> None:
    # docs/REVIEW.md:53 promises this refusal by name: an account is not a seat.
    # Without the guard, `claim: hugoxk-bot at <head>` from the dispatcher is a
    # green PASS whose verified seat is the review account — #393 at the label
    # level.
    claim, error = seat_token.parse_claim(
        f"claim: {label} at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n",
        author=DISPATCHER,
    )

    assert claim is None
    assert error is not None and "account login" in error
    assert label in error


def test_an_account_label_claim_does_not_bind_a_pass(monkeypatch) -> None:
    claim = {
        "user": {"login": DISPATCHER},
        "body": f"claim: HugoXK-bot at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n",
    }
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[claim]
    )

    assert ok is False, detail
    assert "account login" in detail


def test_the_review_account_cannot_dispatch_its_own_seat(monkeypatch) -> None:
    # Security block at `f75928c`: with the review account in the dispatcher set,
    # the credential behind a forged PASS also publishes the claim the gate checks
    # it against, so the token attests nothing about the #393 writer. A claim and
    # a verdict both authored by the review account must not be green.
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(login=REVIEW_ACCOUNT)],
    )

    assert ok is False, detail
    assert "no claim comment for head" in detail


def test_a_main_account_claim_binds_a_review_account_verdict(monkeypatch) -> None:
    # The positive direction of the same invariant: Lead posts the claim with the
    # main credential, the seat signs the verdict, the two sets are disjoint.
    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(login=DISPATCHER)],
    )

    assert ok is True, detail
    assert "seat: PASS bound to Janus Reviewer 1" in detail


def test_a_comment_without_an_author_is_not_a_dispatcher_claim(monkeypatch) -> None:
    # `review_gate` always has a login; a row without one is an API anomaly.
    # Treating it as the operator CLI path (`author is None`) would let an
    # author-less comment authorize a seat, so the empty login must read as
    # "no claim" and refuse the PASS by name.
    comment = {
        "body": f"claim: Janus Reviewer 1 at {HEAD}\nSeat-token-sha256: {SEAT_HASH}\n",
    }
    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[comment]
    )

    assert ok is False, detail
    assert "no claim comment for head" in detail


def test_the_dispatcher_set_is_disjoint_from_the_review_account() -> None:
    assert "hugoxk" in seat_token.DISPATCHER_LOGINS
    assert REVIEW_ACCOUNT.casefold() not in seat_token.DISPATCHER_LOGINS
    assert not seat_token.DISPATCHER_LOGINS & seat_token.ACCOUNT_LOGINS - {"hugoxk"}


# --- the merge gate enforces the same invariant ---------------------------


def test_merge_gate_main_is_red_on_an_unbound_approval(monkeypatch, capsys) -> None:
    spec = importlib.util.spec_from_file_location(
        "merge_gate_seat", SCRIPTS / "merge_gate.py"
    )
    assert spec is not None and spec.loader is not None
    merge_gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(merge_gate)

    _install(monkeypatch, reviews=[_review(_pass(token=None))], comments=[_claim()])
    monkeypatch.setattr(sys, "argv", ["merge_gate.py"])

    code = 0
    try:
        merge_gate.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    out = capsys.readouterr().out

    assert code == 1
    assert "no bare `Seat-token:` line" in out


# --- the operator CLI reads bodies from files, never argv -----------------


def test_the_cli_verifies_from_files(tmp_path: Path, capsys) -> None:
    verdict = tmp_path / "verdict.md"
    claims = tmp_path / "claims.json"
    verdict.write_text(_pass(), encoding="utf-8")
    claims.write_text(json.dumps([_claim()["body"]]), encoding="utf-8")

    code = seat_token.main(
        ["--head", HEAD, "--verdict", str(verdict), "--claims", str(claims)]
    )

    assert code == 0
    assert "seat: PASS bound to Janus Reviewer 1" in capsys.readouterr().out


def test_the_cli_refuses_an_unbound_verdict(tmp_path: Path, capsys) -> None:
    verdict = tmp_path / "verdict.md"
    claims = tmp_path / "claims.json"
    verdict.write_text(_pass(token=None), encoding="utf-8")
    claims.write_text("[]", encoding="utf-8")

    code = seat_token.main(
        ["--head", HEAD, "--verdict", str(verdict), "--claims", str(claims)]
    )

    assert code == 1
    assert "no bare `Seat-token:` line" in capsys.readouterr().out


# --- #557 AC9: the roster is the authority, and Reviewer: must agree --------


def test_a_claim_naming_a_seat_outside_the_roster_is_refused(monkeypatch) -> None:
    """#498's `Janus Reviewer A`: a seat label used to be a free string.

    The dispatcher typed it, so it existed; nothing compared it to a list. The
    refusal names the seat and the roster, because the dispatcher is the one who
    has to post a claim that works.
    """

    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(seat="Janus Reviewer A")],
    )

    assert ok is False
    assert "Janus Reviewer A" in detail, detail
    assert "not a registered reviewer seat" in detail, detail
    assert (
        "Janus Reviewer 1" in detail
        and "Janus Reviewer 2" in detail
        and "Janus Reviewer 3" in detail
    ), detail


def test_a_claim_for_reviewer_3_is_accepted(monkeypatch) -> None:
    """#843 AC1: the third reviewer seat is on the in-repo roster."""

    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[
            _claim(seat="Janus Reviewer 3"),
            _published(seat="Janus Reviewer 3"),
        ],
    )

    assert ok is True, detail
    assert "seat: PASS bound to Janus Reviewer 3" in detail, detail


def test_an_unknown_reviewer_9_seat_is_refused_with_the_full_roster(
    monkeypatch,
) -> None:
    """#843 AC2: an unknown seat is refused and the roster names all three."""

    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(_pass())],
        comments=[_claim(seat="Janus Reviewer 9")],
    )

    assert ok is False
    assert "Janus Reviewer 9" in detail, detail
    assert "not a registered reviewer seat" in detail, detail
    for seat in ("Janus Reviewer 1", "Janus Reviewer 2", "Janus Reviewer 3"):
        assert seat in detail, detail


def test_a_reviewer_3_verdict_under_a_reviewer_3_claim_binds(monkeypatch) -> None:
    """#843 AC3: a Reviewer 3 verdict under a seat-3 claim verifies."""

    body = (
        f"Verdict: PASS at {HEAD}\n\n"
        "Reviewer: Janus Reviewer 3\n"
        f"Seat-token: {SEAT_TOKEN}\n"
    )

    ok, detail = _evaluate(
        monkeypatch,
        reviews=[_review(body)],
        comments=[
            _claim(seat="Janus Reviewer 3"),
            _published(seat="Janus Reviewer 3"),
        ],
    )

    assert ok is True, detail
    assert "seat: PASS bound to Janus Reviewer 3" in detail, detail


def test_a_reviewer_3_verdict_under_a_reviewer_1_claim_is_refused(
    monkeypatch,
) -> None:
    """#843 AC3: a Reviewer 3 verdict cannot ride a Reviewer 1 claim."""

    body = (
        f"Verdict: PASS at {HEAD}\n\n"
        "Reviewer: Janus Reviewer 3\n"
        f"Seat-token: {SEAT_TOKEN}\n"
    )

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(body)], comments=[_claim()]
    )

    assert ok is False
    assert "Reviewer: Janus Reviewer 3" in detail, detail
    assert "Janus Reviewer 1" in detail, detail


def test_the_roster_is_a_single_in_repo_list() -> None:
    # The merge path must not read a tree-external roster at gate time.
    assert seat_token.REVIEWER_SEATS == (
        "Janus Reviewer 1",
        "Janus Reviewer 2",
        "Janus Reviewer 3",
    )
    source = Path(seat_token.__file__).read_text(encoding="utf-8")
    assert "TEAMS.md" not in source


def test_the_verdict_must_name_the_seat_that_claimed_the_head(monkeypatch) -> None:
    """#506: the verdict said `Reviewer: Janus Reviewer 2`, the claim said 1.

    The token matched the claim's digest, so hash binding passed and the merge
    went through; the two names were never compared.
    """

    body = (
        f"Verdict: PASS at {HEAD}\n\n"
        "Reviewer: Janus Reviewer 2\n"
        f"Seat-token: {SEAT_TOKEN}\n"
    )

    ok, detail = _evaluate(monkeypatch, reviews=[_review(body)], comments=[_claim()])

    assert ok is False
    assert "Reviewer: Janus Reviewer 2" in detail, detail
    assert "Janus Reviewer 1" in detail, detail


def test_the_verdict_may_name_the_claiming_seat_in_any_case(monkeypatch) -> None:
    body = (
        f"Verdict: PASS at {HEAD}\n\n"
        "Reviewer: janus reviewer 1\n"
        f"Seat-token: {SEAT_TOKEN}\n"
    )

    ok, detail = _evaluate(monkeypatch, reviews=[_review(body)], comments=[_claim()])

    assert ok is True, detail


def test_a_verdict_without_a_reviewer_line_still_binds(monkeypatch) -> None:
    """Older verdicts carry no declaration; absence is not a mismatch."""

    ok, detail = _evaluate(
        monkeypatch, reviews=[_review(_pass())], comments=[_claim()]
    )

    assert ok is True, detail


def test_two_reviewer_lines_are_refused(monkeypatch) -> None:
    body = (
        f"Verdict: PASS at {HEAD}\n\n"
        "Reviewer: Janus Reviewer 1\n"
        "Reviewer: Janus Reviewer 2\n"
        f"Seat-token: {SEAT_TOKEN}\n"
    )

    ok, detail = _evaluate(monkeypatch, reviews=[_review(body)], comments=[_claim()])

    assert ok is False
    assert "2 `Reviewer:` lines" in detail, detail


# --- #559 item 4: name the ignored claim, and resolve the claim's session ---


def _claim_row(
    *,
    login: str = DISPATCHER,
    comment_id: int | None = 777,
    session: str | None = None,
) -> dict:
    row = _claim(login=login)
    if session is not None:
        row["body"] += f"session: {session}\n"
    if comment_id is not None:
        row["id"] = comment_id
    return row


def test_an_ignored_claim_names_its_author_and_comment_id() -> None:
    """A correctly shaped claim from the review account is ignored by rule.

    The refusal used to say only "no claim comment", which reads as "the
    reviewer forgot" and made the operator post the same comment twice
    (#538/#548). The author rule is the reason, so it must be named.
    """

    seat, detail = seat_token.verify(
        [_claim_row(login=REVIEW_ACCOUNT, comment_id=7440971419)],
        _pass(),
        HEAD,
        verdict_at="2026-12-04T01:00:00Z",
    )

    assert seat is None
    assert "claim comment 7440971419 by HugoXK-bot ignored" in detail
    assert "only a dispatcher login (hugoxk) may claim" in detail


def test_the_claim_parser_reads_a_session_line() -> None:
    claim, error = seat_token.parse_claim(
        _claim_row(session="sess-7")["body"], author=DISPATCHER
    )

    assert error is None
    assert claim is not None
    assert claim.session == "sess-7"


def test_a_claim_with_an_empty_session_line_is_refused() -> None:
    claim, error = seat_token.parse_claim(
        _claim()["body"] + "session:\n", author=DISPATCHER
    )

    assert claim is None
    assert "`session:` line with no session id" in error


def test_a_session_with_a_live_record_binds() -> None:
    seat, detail = seat_token.verify(
        [_claim_row(session="sess-7"), _published()],
        _pass(),
        HEAD,
        verdict_at="2026-12-04T01:00:00Z",
        live_sessions=["sess-7"],
    )

    assert seat == "Janus Reviewer 1"
    assert "claim session sess-7 live" in detail


def test_a_session_with_no_live_record_is_refused() -> None:
    seat, detail = seat_token.verify(
        [_claim_row(session="dead-session")],
        _pass(),
        HEAD,
        verdict_at="2026-12-04T01:00:00Z",
        live_sessions=["sess-7"],
    )

    assert seat is None
    assert "dead-session" in detail
    assert "no live session has that id" in detail


def test_a_session_is_recorded_when_no_live_list_is_supplied() -> None:
    """Not bound silently: the binding line carries the unresolved session."""

    seat, detail = seat_token.verify(
        [_claim_row(session="sess-7"), _published()],
        _pass(),
        HEAD,
        verdict_at="2026-12-04T01:00:00Z",
    )

    assert seat == "Janus Reviewer 1"
    assert "claim session sess-7 recorded" in detail
    assert "not resolved against a live-session list" in detail


# --- #565: duplicate live verdicts at one head ----------------------------


def test_two_live_passes_by_one_seat_are_refused_naming_both(monkeypatch) -> None:
    older = _review(_pass(), stamp="2026-12-04T01:00:00Z")
    older["id"] = 11
    newer = _review(_pass(), stamp="2026-12-04T02:00:00Z")
    newer["id"] = 12

    ok, detail = _evaluate(monkeypatch, reviews=[older, newer], comments=[_claim()])

    assert ok is False
    assert "2 live verdicts" in detail
    assert "review 11 APPROVED" in detail and "review 12 APPROVED" in detail


def test_a_dismissed_older_pass_does_not_block_a_new_one(monkeypatch) -> None:
    older = _review(_pass(), stamp="2026-12-04T01:00:00Z")
    older["id"] = 11
    older["state"] = "DISMISSED"
    newer = _review(_pass(), stamp="2026-12-04T02:00:00Z")
    newer["id"] = 12

    ok, detail = _evaluate(monkeypatch, reviews=[older, newer], comments=[_claim()])

    assert ok is True, detail
