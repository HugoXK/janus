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

The raw token is delivered to the seat out of band and never appears in a public
comment; only its sha256 is public. One token per (seat, head): it is void when
the head moves, and a second token for the same seat and head is refused rather
than accepted. Fenced and quoted copies are stripped before parsing, so a
verdict that quotes an example still matches its own bare line and a quoted
example never counts as the line.

This module is the one parser for both callers: ``review_gate.evaluate()`` (and
therefore ``merge_gate.py`` and the merge-gate workflow) imports it, and the
operator's ``check-verdict.sh`` can call ``python3 .github/scripts/seat_token.py``
with the claim and verdict bodies read from the PR.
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


def parse_claim(body: str) -> tuple[Optional[Claim], Optional[str]]:
    """Parse one claim comment; ``(None, None)`` when it is not a claim at all.

    A comment is a claim when its first non-empty line is the `claim:` line or
    when it carries a `Seat-token-sha256:` line. A claim line without the hash
    is refused rather than ignored: ignoring it would fail open for a dispatcher
    that forgot to issue a token.
    """

    lines = [line.strip() for line in strip_noise(body).splitlines() if line.strip()]
    if not lines:
        return None, None
    claim_match = CLAIM_RE.match(lines[0])
    hashes = [TOKEN_HASH_RE.match(line) for line in lines]
    hash_lines = [match for match in hashes if match is not None]
    if claim_match is None and not hash_lines:
        return None, None
    if claim_match is None:
        return None, (
            "seat: claim comment carries `Seat-token-sha256:` but no leading "
            "`claim: <seat> at <40-hex head>` line"
        )
    if not hash_lines:
        return None, (
            f"seat: claim for {claim_match.group('seat')} at "
            f"{claim_match.group('head')} has no `Seat-token-sha256:` line"
        )
    if len(hash_lines) > 1:
        return None, (
            f"seat: claim comment carries {len(hash_lines)} `Seat-token-sha256:` "
            "lines; one claim comment names exactly one seat and one token"
        )
    seat = claim_match.group("seat").strip()
    if not SEAT_LABEL_RE.match(seat):
        return None, f"seat: {seat!r} is not a reviewer seat label"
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


def verify(
    claim_bodies: list[str], verdict_body: str, head: str
) -> tuple[Optional[str], str]:
    """Return ``(seat, message)``; a ``None`` seat means the verdict is refused."""

    token, error = parse_verdict(verdict_body)
    if error is not None:
        return None, error
    assert token is not None  # parse_verdict returns a token or an error

    claims: list[Claim] = []
    for body in claim_bodies:
        claim, claim_error = parse_claim(body)
        if claim_error is not None:
            return None, claim_error
        if claim is not None:
            claims.append(claim)

    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    matching = [claim for claim in claims if claim.token_sha256 == digest]
    if not matching:
        if any(claim.head == head for claim in claims):
            return None, (
                f"seat: Seat-token does not match the claim's "
                f"Seat-token-sha256 at {head} (sha256 {digest})"
            )
        return None, (
            f"seat: no claim comment for head {head} — a PASS needs "
            "`claim: <seat> at <40 hex>` with its `Seat-token-sha256:`"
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
    parser.add_argument("--claims", required=True, help="JSON array of claim bodies")
    args = parser.parse_args(argv)

    verdict_path = Path(args.verdict)
    claims_path = Path(args.claims)
    verdict = verdict_path.read_text(encoding="utf-8")
    claims = json.loads(claims_path.read_text(encoding="utf-8"))
    if not isinstance(claims, list) or not all(isinstance(row, str) for row in claims):
        print("seat: --claims must be a JSON array of comment bodies", file=sys.stderr)
        return 2
    seat, message = verify(claims, verdict, args.head)
    print(message)
    return 0 if seat is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
