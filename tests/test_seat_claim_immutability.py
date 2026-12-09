"""A claim must be immutable before it can authorise a verdict (#749).

GitHub lets a different account edit an issue comment in place. The account that
signs verdicts could therefore rewrite the digest line of a dispatcher claim and
then sign a PASS checked against its own edit. These tests pin the two
directions of that bypass, the self-edit rule, and the fact that a fresh claim
still works after an edited one.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import seat_token  # noqa: E402

HEAD = "a" * 40
OLD = "b" * 40
# A 32-hex literal is what the secret scanner reads as a generic API key; the
# seed is concatenated at run time so the fixture is a token, not a credential.
_SEED = "0123456789abcdef"
TOKEN = _SEED + _SEED
HASH = hashlib.sha256(TOKEN.encode("ascii")).hexdigest()
SEAT = "Janus Reviewer 1"
CREATED = "2026-12-09T00:00:00Z"
VERDICT_AT = "2026-12-09T01:00:00Z"


def _pass(head: str = HEAD, token: str = TOKEN) -> str:
    return f"Verdict: PASS at {head}\nSeat-token: {token}\n"


def _publication(*, head: str = HEAD, digest: str = HASH) -> dict:
    return {
        "user": {"login": "HugoXK-bot"},
        "body": (
            "Seat digest for Janus Reviewer 1 — this is not a claim.\n"
            f"Head {head}\nSeat-token-sha256: {digest}\n"
        ),
        "created_at": "2026-12-08T23:59:00Z",
    }


def _claim(
    *,
    head: str = HEAD,
    digest: str = HASH,
    created: str | None = CREATED,
    updated: str | None = CREATED,
    editor: str | None = None,
    login: str = "HugoXK",
) -> dict:
    row: dict = {
        "user": {"login": login},
        "body": f"claim: {SEAT} at {head}\nSeat-token-sha256: {digest}\n",
    }
    if created is not None:
        row["created_at"] = created
    if updated is not None:
        row["updated_at"] = updated
    if editor is not None:
        row["editor"] = {"login": editor}
    return row


def _legacy(*, head: str = HEAD, updated: str | None = "2026-12-09T00:05:00Z") -> dict:
    row: dict = {
        "user": {"login": "HugoXK"},
        "body": f"claim: {SEAT} at {head}\n",
        "created_at": CREATED,
    }
    if updated is not None:
        row["updated_at"] = updated
    return row


def _verify(*comments: dict):
    return seat_token.verify(
        list(comments), _pass(), HEAD, verdict_at=VERDICT_AT
    )


def test_an_unedited_claim_binds() -> None:
    seat, detail = _verify(_publication(), _claim())
    assert seat == SEAT, detail


def test_a_claim_edited_after_creation_is_refused() -> None:
    seat, detail = _verify(
        _publication(),
        _claim(updated="2026-12-09T00:00:05Z"),
    )
    assert seat is None
    assert "HugoXK" in detail
    assert CREATED in detail and "2026-12-09T00:00:05Z" in detail
    assert "edited" in detail and "immutable" in detail


def test_a_two_second_gap_is_still_unedited() -> None:
    seat, detail = _verify(
        _publication(),
        _claim(updated="2026-12-09T00:00:02Z"),
    )
    assert seat == SEAT, detail


def test_an_edit_that_removes_the_digest_line_is_refused() -> None:
    seat, detail = _verify(_publication(), _legacy())
    assert seat is None
    assert "edited" in detail
    assert "immutable" in detail


def test_an_edit_that_inserts_a_digest_line_is_refused() -> None:
    inserted = _legacy()
    inserted["body"] += f"Seat-token-sha256: {HASH}\n"
    seat, detail = _verify(_publication(), inserted)
    assert seat is None
    assert "edited" in detail


def test_a_self_edit_is_refused_too() -> None:
    # The editor and author are the same account; the rule does not depend on
    # which login edited, because the body a verdict reads may still have moved.
    seat, detail = _verify(
        _publication(),
        _claim(updated="2026-12-09T00:10:00Z", editor="HugoXK"),
    )
    assert seat is None
    assert "edited" in detail


def test_the_editor_field_refuses_even_when_timestamps_match() -> None:
    seat, detail = _verify(
        _publication(),
        _claim(editor="HugoXK-bot"),
    )
    assert seat is None
    assert "HugoXK-bot" in detail
    assert "edited" in detail


def test_a_claim_without_updated_at_cannot_authorise() -> None:
    seat, detail = _verify(_publication(), _claim(updated=None))
    assert seat is None
    assert "no updated_at" in detail


def test_a_fresh_claim_still_binds_after_an_edited_one() -> None:
    seat, detail = _verify(
        _publication(),
        _claim(updated="2026-12-09T00:05:00Z"),
        _claim(),
    )
    assert seat == SEAT, detail


def test_an_edited_claim_at_another_head_does_not_block() -> None:
    seat, detail = _verify(
        _publication(),
        _claim(head=OLD, updated="2026-12-09T00:05:00Z"),
        _claim(),
    )
    assert seat == SEAT, detail
