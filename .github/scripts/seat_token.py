"""Bind an accepted verdict to the reviewer seat that claimed the head (#399).

``Written-by:`` is a human label, not an authorization: on `#393` a
non-seat writer produced a PASS signed with the review-side GitHub account and
the gate could not tell it from a real seat. A verdict is now accepted only when
it carries a token whose hash the seat dispatcher published in the claim comment
for that exact head.

Claim comment (written by the seat dispatcher, one seat per comment)::

    claim: <seat> at <40-hex head>
    Seat-token-sha256: <64 hex>

Verdict body, exactly one bare line::

    Seat-token: <32 hex>

The raw token travels out of band (the dispatcher's chat with the seat). The
verdict body is public, so the token is public from the moment the seat posts
it, and the guarantee is deliberately narrower than secrecy: the token is bound
to one head, so a copy replayed at this head adds a second PASS for the same
seat, which seat counting already treats as one seat, and a copy replayed at a
moved head is void. What the public digest buys is that a reader cannot mint a
verdict line that was never issued. One token per (seat, head): it is void when
the head moves, and a second token for the same seat and head is refused rather
than accepted. Fenced and quoted copies are stripped before parsing, so a
verdict that quotes an example still matches its own bare line and a quoted
example never counts as the line.

Only a claim written by the dispatcher counts, and the dispatcher is the main
account (``DISPATCHER_LOGINS``), never the review account that signs verdicts. If
the two sets overlapped, the credential that produces a forged PASS could also
publish the claim the gate checks it against, and the token would attest nothing
about the ``#393`` writer. Claims are posted by the Lead with the main credential,
not by the seat. A comment from any other account is never evidence and never a
veto, because a public repository lets any account post ``claim: <anything> at
<head>`` and a gate that reads it would be refusable from outside the team. Two
kinds of dispatcher comment are deliberately ignored rather than refused:

* a pre-protocol claim (a ``claim:`` line with no ``Seat-token-sha256:`` line at
  all) — it is an old comment that cannot be deleted and cannot authorize
  anything either, since a token has no digest to match; and
* any comment that is not claim-shaped.

A dispatcher comment that does intend the protocol and is malformed (a
``Seat-token-sha256:`` line whose value is not 64 hex, a hash with no leading
claim line, two hash lines, an invalid seat label) is refused by name: that is a
dispatch-side mistake the operator can fix, and silently ignoring it would make
the seat wait for a claim the gate never read.

This module is the one parser for both callers: ``review_gate.evaluate()`` (and
therefore ``merge_gate.py`` and the merge-gate workflow) imports it, and the
operator's ``check-verdict.sh`` can call ``python3 .github/scripts/seat_token.py``
with the claim comments and the verdict body read from the PR.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple, Optional

FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
CLAIM_RE = re.compile(
    r"^claim:\s*(?P<seat>.+?)\s+at\s+(?P<head>[0-9a-fA-F]{40})\s*$", re.IGNORECASE
)
TOKEN_HASH_RE = re.compile(r"^Seat-token-sha256:\s*(?P<value>[0-9a-fA-F]{64})\s*$")
TOKEN_LINE_RE = re.compile(r"^Seat-token:\s*(?P<value>\S*)\s*$", re.IGNORECASE)
WRITTEN_BY_RE = re.compile(
    r"^Written-by:\s*(?P<value>.+?)\s*$", re.IGNORECASE | re.MULTILINE
)
SEAT_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 ._/-]{0,63}$")

HEAD_HEX_LEN = 40
TOKEN_HEX_LEN = 32
HASH_HEX_LEN = 64

# The review-side and developer logins this repo has used. `Written-by:` naming
# one of them is the #393 failure mode: an account is not a seat.
ACCOUNT_LOGINS = frozenset({"hugoxk", "hugoxk-bot"})

# Who may publish a seat claim: the main account the Lead already posts handoff
# comments from. It must stay disjoint from the account that signs verdicts
# (`review_gate.REVIEWER_LOGIN`, `hugoxk-bot`). If a seat could claim its own
# head, the credential behind a forged PASS could publish the claim the gate
# checks it against, and the token would prove nothing about the #393 writer —
# the exact failure this module exists to close. A claim-shaped comment from any
# other login is ignored, not refused.
DISPATCHER_LOGINS = frozenset({"hugoxk"})

TOKEN_MISSING = (
    "seat: verdict has no bare `Seat-token:` line — a PASS needs "
    "`Seat-token: <32 hex>` on its own line, bound to a claim at this head"
)


class Claim(NamedTuple):
    seat: str
    head: str
    token_sha256: str


def strip_noise(body: str) -> str:
    """Drop fenced code blocks and `>`-quoted lines before parsing.

    One implementation for the verdict parser and the seat parser: a claim line
    or a token quoted inside a fence is an example, never evidence.
    """

    kept: list[str] = []
    fence: Optional[str] = None
    for line in (body or "").splitlines():
        match = FENCE_RE.match(line)
        if fence is None:
            if match:
                fence = match.group(1)[0]
                continue
            if line.lstrip().startswith(">"):
                continue
            kept.append(line)
        else:
            if match and match.group(1)[0] == fence:
                fence = None
            continue
    return "\n".join(kept)


HASH_PREFIX = "seat-token-sha256:"


def _claim_line(body: str) -> Optional[re.Match[str]]:
    """The `claim:` line when it is a comment's first non-empty line, else None."""

    for line in strip_noise(body).splitlines():
        if line.strip():
            return CLAIM_RE.match(line.strip())
    return None


def is_legacy_claim(body: str) -> bool:
    """A claim-shaped comment from before the protocol: no hash line at all.

    It cannot authorize anything (a token needs a digest to match) and the
    author cannot delete it, so it is ignored rather than refused. Returning
    True only feeds the refusal message when no claim matches.
    """

    if _claim_line(body) is None:
        return False
    return not any(
        line.strip().casefold().startswith(HASH_PREFIX)
        for line in strip_noise(body).splitlines()
    )


def parse_claim(
    body: str, *, author: Optional[str] = None
) -> tuple[Optional[Claim], Optional[str]]:
    """Parse one claim comment; ``(None, None)`` when it is not a claim at all.

    ``author`` is the comment's login. When it is given and is not a dispatcher
    login, the comment is not a claim: it is someone else's text on a public PR
    and it must neither authorize a PASS nor refuse one. That includes the
    review-side account, which signs verdicts and must not also be able to issue
    the claim they are checked against. When it is ``None`` the caller supplied
    the body without an author (the operator CLI), and the body is treated as
    dispatcher-authored.

    A dispatcher comment that is claim-shaped but carries no hash line is a
    pre-protocol claim and is ignored (see :func:`is_legacy_claim`). A
    dispatcher comment that carries a `Seat-token-sha256:` line is protocol
    intent, and any defect in it is refused by name.
    """

    if author is not None and author.strip().casefold() not in DISPATCHER_LOGINS:
        return None, None
    lines = [line.strip() for line in strip_noise(body).splitlines() if line.strip()]
    if not lines:
        return None, None
    claim_match = CLAIM_RE.match(lines[0])
    hash_prefixed = [
        line for line in lines if line.casefold().startswith(HASH_PREFIX)
    ]
    hash_lines = [match for match in map(TOKEN_HASH_RE.match, lines) if match]
    if claim_match is None and not hash_prefixed:
        return None, None
    if claim_match is None:
        return None, (
            "seat: claim comment carries `Seat-token-sha256:` but no leading "
            "`claim: <seat> at <40-hex head>` line"
        )
    if not hash_prefixed:
        return None, None  # pre-protocol claim: ignored, never authorizes
    if not hash_lines:
        return None, (
            f"seat: claim for {claim_match.group('seat')} at "
            f"{claim_match.group('head')} has a `Seat-token-sha256:` line that "
            f"is not {HASH_HEX_LEN} hex characters"
        )
    if len(hash_lines) > 1:
        return None, (
            f"seat: claim comment carries {len(hash_lines)} `Seat-token-sha256:` "
            "lines; one claim comment names exactly one seat and one token"
        )
    seat = claim_match.group("seat").strip()
    if not SEAT_LABEL_RE.match(seat):
        return None, f"seat: {seat!r} is not a reviewer seat label"
    if seat.casefold() in ACCOUNT_LOGINS:
        # `#393` at the label level: an account that signs verdicts must not
        # also name the seat, or the label is a second way to be the #393
        # writer with a green gate.
        return None, f"seat: {seat!r} is an account login, not a seat"
    return (
        Claim(
            seat=seat,
            head=claim_match.group("head").lower(),
            token_sha256=hash_lines[0].group("value").lower(),
        ),
        None,
    )


def parse_verdict(body: str) -> tuple[Optional[str], Optional[str]]:
    """The single bare token in a verdict body, or the named reason it is absent."""

    stripped = strip_noise(body)
    written = WRITTEN_BY_RE.search(stripped)
    if written is not None and written.group("value").casefold() in ACCOUNT_LOGINS:
        return None, (
            f"seat: `Written-by:` names the GitHub account "
            f"{written.group('value')}, not a reviewer seat — attribution is "
            "not authorization"
        )
    token_lines = [
        match for line in stripped.splitlines() if (match := TOKEN_LINE_RE.match(line.strip()))
    ]
    if not token_lines:
        return None, TOKEN_MISSING
    if len(token_lines) > 1:
        return None, (
            f"seat: verdict carries {len(token_lines)} `Seat-token:` lines; "
            "exactly one bare line is required"
        )
    token = token_lines[0].group("value")
    if len(token) != TOKEN_HEX_LEN or not all(char in "0123456789abcdefABCDEF" for char in token):
        return None, (
            f"seat: `Seat-token:` must be {TOKEN_HEX_LEN} hex characters, got {token!r}"
        )
    return token.lower(), None


def _as_comments(
    entries: "list[object]",
) -> "list[tuple[Optional[str], str]]":
    """Normalize ``(login, body)`` pairs, ``{"login","body"}`` dicts and bodies.

    ``review_gate`` passes ``(login, body)`` pairs straight from the issue-comments
    API, so a stranger's comment keeps its author. A bare body has no author: it
    comes from the operator CLI, which reads bodies it selected itself. An API
    row whose login is missing or empty stays ``""`` rather than becoming ``None``:
    ``None`` is the trusted operator path, and a comment nobody is attributed to
    must not inherit it. ``""`` is not a dispatcher login, so it is not a claim.
    """

    comments: list[tuple[Optional[str], str]] = []
    for entry in entries:
        if isinstance(entry, str):
            comments.append((None, entry))
        elif isinstance(entry, dict):
            login = entry.get("login")
            comments.append(
                ("" if login is None else str(login), str(entry.get("body") or ""))
            )
        else:
            login, body = entry  # a (login, body) pair
            comments.append(("" if login is None else str(login), str(body or "")))
    return comments


def verify(
    claim_comments: "list[object]", verdict_body: str, head: str
) -> tuple[Optional[str], str]:
    """Return ``(seat, message)``; a ``None`` seat means the verdict is refused.

    ``claim_comments`` are the PR's issue comments as ``(login, body)`` pairs (or
    ``{"login", "body"}`` dicts, or bare bodies from the operator CLI). Only a
    claim written by a dispatcher login is read: anyone can post a claim-shaped
    comment on a public PR, and one of those must not be able to refuse a merge.
    """

    token, error = parse_verdict(verdict_body)
    if error is not None:
        return None, error
    assert token is not None  # parse_verdict returns a token or an error

    claims: list[Claim] = []
    legacy = 0
    for author, body in _as_comments(claim_comments):
        claim, claim_error = parse_claim(body, author=author)
        if claim_error is not None:
            return None, claim_error
        if claim is not None:
            claims.append(claim)
        elif (author is None or author.strip().casefold() in DISPATCHER_LOGINS) and (
            is_legacy_claim(body)
        ):
            legacy += 1

    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    matching = [claim for claim in claims if claim.token_sha256 == digest]
    if not matching:
        if any(claim.head == head for claim in claims):
            claimed = sorted(
                {claim.token_sha256 for claim in claims if claim.head == head}
            )
            return None, (
                f"seat: Seat-token does not match the claim's "
                f"Seat-token-sha256 at {head} (verdict token hashes to {digest}, "
                f"the claim carries {', '.join(claimed)})"
            )
        note = (
            f"; {legacy} claim-shaped comment(s) carried no "
            "`Seat-token-sha256:` line and were ignored"
            if legacy
            else ""
        )
        # Name the digest to post and where the existing claims sit. "No claim
        # comment" alone reads as "the reviewer forgot": twice in one afternoon
        # the claim existed at an older head, and the operator had to hash the
        # token by hand to discover the digest the gate wanted.
        stale = sorted({claim.head for claim in claims})
        where = (
            f"; claims exist at {', '.join(h[:7] for h in stale)}, not here"
            if stale
            else ""
        )
        return None, (
            f"seat: no claim comment for head {head} — a PASS needs "
            f"`claim: <seat> at <40 hex>` with its `Seat-token-sha256:`{note}"
            f"{where}. Post `Seat-token-sha256: {digest}` — that is the sha256 of "
            f"the bare token line in the verdict, not of the whole comment"
        )

    at_head = [claim for claim in matching if claim.head == head]
    if not at_head:
        return None, (
            f"seat: the token was issued for {matching[0].head}, not the current "
            f"head {head}; a token is void when the head moves"
        )

    seats = sorted({claim.seat.casefold() for claim in at_head})
    if len(seats) > 1:
        return None, (
            f"seat: the same token is claimed by {len(seats)} seats "
            f"({', '.join(seats)}); one token belongs to one seat"
        )
    seat = at_head[0].seat
    same_seat = [
        claim
        for claim in claims
        if claim.head == head and claim.seat.casefold() == seat.casefold()
    ]
    hashes = {claim.token_sha256 for claim in same_seat}
    if len(hashes) > 1:
        return None, (
            f"seat: seat {seat} has {len(hashes)} Seat-token-sha256 values at "
            f"{head}; a second token for the same seat and head is refused"
        )
    return seat, f"seat: PASS bound to {seat} at {head[:7]}"


def main(argv: Optional[list[str]] = None) -> int:
    """CLI for the operator path: bodies are read from files, not arguments.

    A token must never reach an argv or a shell history. ``--claims`` is a JSON
    array of comment bodies; ``--verdict`` is a file holding the verdict body.
    """

    parser = argparse.ArgumentParser(description="verify a seat-token verdict")
    parser.add_argument("--head", required=True, help="the PR's current head sha")
    parser.add_argument("--verdict", required=True, help="file with the verdict body")
    parser.add_argument(
        "--claims",
        required=True,
        help='JSON array of {"login","body"} comment objects (a bare body is '
        "accepted only from the operator)",
    )
    args = parser.parse_args(argv)

    verdict_path = Path(args.verdict)
    claims_path = Path(args.claims)
    verdict = verdict_path.read_text(encoding="utf-8")
    claims = json.loads(claims_path.read_text(encoding="utf-8"))
    if not isinstance(claims, list):
        print(
            'seat: --claims must be a JSON array of {"login","body"} objects',
            file=sys.stderr,
        )
        return 2
    for row in claims:
        ok = isinstance(row, str) or (
            isinstance(row, dict) and isinstance(row.get("body"), str)
        )
        if not ok:
            print(
                'seat: --claims entries must be {"login","body"} objects',
                file=sys.stderr,
            )
            return 2
    seat, message = verify(claims, verdict, args.head)
    print(message)
    return 0 if seat is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
