"""Bind an accepted verdict to the reviewer seat that claimed the head (#399).

``Written-by:`` is a human label, not an authorization: on `#393` a
non-seat writer produced a PASS signed with the review-side GitHub account and
the gate could not tell it from a real seat. A verdict is now accepted only when
it carries a token whose hash the seat dispatcher published in the claim comment
for that exact head.

Claim comment (written by the seat dispatcher, one seat per comment)::

    claim: <seat> at <40-hex head>
    Seat-token-sha256: <64 hex>

Before a claim can be minted, the review account (`HugoXK-bot`) publishes the
digest in a comment it authored — prose first, the digest on a bare line::

    <any prose, naming the head it is for>
    Seat-token-sha256: <64 hex>

The comment names the head in its prose or in an optional `claim:` line (which,
when present, must name the same head). Exactly one bare digest line is
evidence; duplicate lines or duplicate digests are refused. A digest published
by the dispatcher account is not a publication: the two credentials stay
disjoint. `verify()` reads the same publications, so a verdict is refused when
the digest its claim carries was never published by the review account for
that head — a hand-typed #652-style claim no longer binds.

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
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Sequence

FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
CLAIM_RE = re.compile(
    r"^claim:\s*(?P<seat>.+?)\s+at\s+(?P<head>[0-9a-fA-F]{40})\s*$", re.IGNORECASE
)
TOKEN_HASH_RE = re.compile(r"^Seat-token-sha256:\s*(?P<value>[0-9a-fA-F]{64})\s*$")
# A seat publishes a digest in prose, sometimes in backticks (#656).
PUBLISHED_HASH_RE = re.compile(
    r"Seat-token-sha256:\s*`?(?P<value>[0-9a-fA-F]{64})", re.IGNORECASE
)
PUBLISHED_HEAD_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{8,40}(?![0-9a-fA-F])")
TOKEN_LINE_RE = re.compile(r"^Seat-token:\s*(?P<value>\S*)\s*$", re.IGNORECASE)
SESSION_RE = re.compile(r"^session:\s*(?P<value>\S+)\s*$", re.IGNORECASE)
WRITTEN_BY_RE = re.compile(
    r"^Written-by:\s*(?P<value>.+?)\s*$", re.IGNORECASE | re.MULTILINE
)
REVIEWER_LINE_RE = re.compile(r"^Reviewer:\s*(?P<value>.*?)\s*$", re.IGNORECASE)
SEAT_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 ._/-]{0,63}$")

HEAD_HEX_LEN = 40
TOKEN_HEX_LEN = 32
HASH_HEX_LEN = 64

# The review-side and developer logins this repo has used. `Written-by:` naming
# one of them is the #393 failure mode: an account is not a seat.
ACCOUNT_LOGINS = frozenset({"hugoxk", "hugoxk-bot"})

# The reviewer seats this repo recognises (#557 AC9, #843). One in-repo list,
# imported by both callers; the merge path never reads a tree-external roster,
# so a seat that exists only in a chat note has no authority here. The names are
# the ones production claims have used (`#491`'s T3 pair, `#506`, and the third
# seat summarised in #843). Keep this a literal tuple: a gate that derives the
# roster from a mutable file would let the file mint a seat.
REVIEWER_SEATS = ("Janus Reviewer 1", "Janus Reviewer 2", "Janus Reviewer 3")

# Who may publish a seat claim: the main account the Lead already posts handoff
# comments from. It must stay disjoint from the account that signs verdicts
# (`review_gate.REVIEWER_LOGIN`, `hugoxk-bot`). If a seat could claim its own
# head, the credential behind a forged PASS could publish the claim the gate
# checks it against, and the token would prove nothing about the #393 writer —
# the exact failure this module exists to close. A claim-shaped comment from any
# other login is ignored, not refused.
DISPATCHER_LOGINS = frozenset({"hugoxk"})

# The review-side account whose publications `mint` reads (#656); a literal.
SEAT_PUBLISHING_LOGINS = frozenset({"hugoxk-bot"})

# The case the accounts are written in, for refusals a human reads.
LOGIN_DISPLAY = {"hugoxk": "HugoXK", "hugoxk-bot": "HugoXK-bot"}


def _logins(logins: "Sequence[str]") -> str:
    """A refusal-ready list of logins, in their repository spelling."""

    return ", ".join(
        LOGIN_DISPLAY.get(login.casefold(), login) for login in sorted(logins)
    )

TOKEN_MISSING = (
    "seat: verdict has no bare `Seat-token:` line — a PASS needs "
    "`Seat-token: <32 hex>` on its own line, bound to a claim at this head"
)


class Comment(NamedTuple):
    """One issue comment as the gate sees it.

    ``updated_at`` and ``editor`` are the immutability evidence (#749): GitHub
    records a cross-account edit in ``editor`` (GraphQL) and moves
    ``updated_at`` in REST. A comment whose body is a claim may only authorise a
    verdict when both agree it was never edited.
    """

    login: Optional[str]
    body: str
    created_at: Optional[str]
    id: Optional[int]
    updated_at: Optional[str]
    editor: Optional[str]


class Claim(NamedTuple):
    seat: str
    head: str
    token_sha256: str
    # When the comment was created, as the API reports it. A claim is "I am
    # taking this seat", a verdict is "I am done", so a claim later than the
    # verdict it binds is a ticket bought after the race (#545). ``None`` means
    # the caller could not supply a time: refused for a real login, allowed for
    # the operator CLI, whose bodies are files.
    created_at: Optional[str] = None
    # The DSH session that claimed the seat (#559 item 4). Optional: a claim
    # without it behaves exactly as before. When it is present, ``verify()``
    # resolves it against the live-session list the dispatcher supplies and
    # records it in the binding line; a session that resolves to nothing is
    # refused rather than bound silently.
    session: Optional[str] = None


#: How many distinct claimed seats each risk tier asks for (#556). The table
#: lives here, not in a gate, because ``review_gate.py`` (the branch-protected
#: check) and ``scripts/check-verdict.py`` (the merge script's check) both import
#: this module: one copy means the two paths cannot answer "how many seats" with
#: two different numbers for the same PR.
SEATS_BY_TIER = {"risk:t3": 2, "risk:t2": 1, "risk:t1": 1}


def declared_tier(labels: object) -> Optional[str]:
    """The highest ``risk:`` tier named by *labels*, case-insensitively."""

    dense = {str(label).casefold() for label in labels or ()}  # type: ignore[union-attr]
    for tier in ("risk:t3", "risk:t2", "risk:t1"):
        if tier in dense:
            return tier
    return None


def seats_required(labels: object) -> int:
    """How many distinct claimed seats the declared tier asks for (0 = untiered)."""

    tier = declared_tier(labels)
    return SEATS_BY_TIER[tier] if tier else 0


def seats_for_rank(rank: int) -> int:
    """Seats for an effective tier rank: T3 two, everything else one (#556).

    The path floor tops out at T2 (``merge_gate.RISK_FLOOR``), and T2 asks for
    one seat, so only a declared ``risk:T3`` can raise the count. A PR with no
    tier is held to one seat, exactly as before.
    """

    return 2 if rank >= 3 else 1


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
    body: str, *, author: Optional[str] = None, created_at: Optional[str] = None
) -> tuple[Optional[Claim], Optional[str]]:
    """Parse one claim comment; ``(None, None)`` when it is not a claim at all.

    ``author`` is the comment's login. When it is given and is not a dispatcher
    login, the comment is not a claim: it is someone else's text on a public PR
    and it must neither authorize a PASS nor refuse one. That includes the
    review-side account, which signs verdicts and must not also be able to issue
    the claim they are checked against. When it is ``None`` the caller supplied
    the body without an author (the operator CLI), and the body is treated as
    dispatcher-authored.

    ``created_at`` is the comment's creation time as the API reports it. It is
    carried on the claim so that :func:`verify` can refuse a claim posted after
    the verdict it authorizes (#545); the tie rule lives there.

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
    session_prefixed = [
        line for line in lines if line.casefold().startswith("session:")
    ]
    session_lines = [match for match in map(SESSION_RE.match, lines) if match]
    if session_prefixed and not session_lines:
        return None, (
            f"seat: claim for {claim_match.group('seat')} at "
            f"{claim_match.group('head')} has a `session:` line with no "
            "session id"
        )
    if len(session_lines) > 1:
        return None, (
            f"seat: claim comment carries {len(session_lines)} `session:` lines; "
            "one claim names one session"
        )
    seat = claim_match.group("seat").strip()
    if not SEAT_LABEL_RE.match(seat):
        return None, f"seat: {seat!r} is not a reviewer seat label"
    if seat.casefold() in ACCOUNT_LOGINS:
        # `#393` at the label level: an account that signs verdicts must not
        # also name the seat, or the label is a second way to be the #393
        # writer with a green gate.
        return None, f"seat: {seat!r} is an account login, not a seat"
    if seat.casefold() not in {name.casefold() for name in REVIEWER_SEATS}:
        # #557 AC9: a seat label was a free string, so `#498`'s `Janus Reviewer A`
        # was a seat the dispatcher could mint by typing it. The roster is the
        # authority, and an unknown name is refused with the names that would work.
        return None, (
            f"seat: {seat!r} is not a registered reviewer seat; the roster is "
            f"{', '.join(REVIEWER_SEATS)} — a claim must name one of them"
        )
    return (
        Claim(
            seat=seat,
            head=claim_match.group("head").lower(),
            token_sha256=hash_lines[0].group("value").lower(),
            created_at=(created_at or "").strip() or None,
            session=session_lines[0].group("value") if session_lines else None,
        ),
        None,
    )


def instant(value: Optional[str]) -> Optional[datetime]:
    """Parse an API timestamp into an aware UTC instant; ``None`` when unusable.

    GitHub reports seconds since the epoch as ``2026-12-05T12:33:18Z``. Anything
    that does not parse is "no time", never "the beginning of time": an
    unreadable timestamp must not silently lose an ordering refusal.
    """

    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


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


def parse_reviewer(body: str) -> tuple[Optional[str], Optional[str]]:
    """The verdict's declared ``Reviewer:`` name, or why it cannot be read.

    ``#506`` is the instance this exists for: the verdict said
    ``Reviewer: Janus Reviewer 2`` while the claim named ``Janus Reviewer 1``, the
    token matched the claim's digest, and the merge went through because nothing
    compared the two names. The declaration is optional (older verdicts carry
    none), but when it is present it must agree with the seat that claimed the
    head.
    """

    matches = [
        match
        for line in strip_noise(body).splitlines()
        if (match := REVIEWER_LINE_RE.match(line.strip()))
    ]
    if not matches:
        return None, None
    if len(matches) > 1:
        return None, (
            f"seat: verdict carries {len(matches)} `Reviewer:` lines; exactly one "
            "declares the seat that signs it"
        )
    return matches[0].group("value").strip(), None


def _editor_login(value: object) -> Optional[str]:
    """An API ``editor`` field as a login, or ``None`` when nobody edited it."""

    if isinstance(value, dict):
        value = value.get("login")
    text = "" if value is None else str(value).strip()
    return text or None


def _as_comments(entries: "Sequence[object]") -> "list[Comment]":
    """Normalize comment entries into :class:`Comment` rows.

    ``review_gate`` and ``check-verdict`` pass the issue-comment API rows
    straight through, so a stranger's comment keeps its author and every claim
    keeps the time it was posted and the id a refusal can name (#559 item 4).
    ``updated_at``/``editor`` are carried for the immutability rule (#749). A
    ``(login, body[, created_at[, id[, updated_at[, editor]]]])`` row and a bare
    body are still accepted: the operator CLI reads bodies it selected itself,
    and a caller that has no timestamp must not be silently given one. A bare
    body has no author: ``None`` is the trusted operator path, and a comment
    nobody is attributed to must not inherit it. An API row whose login is
    missing or empty stays ``""`` rather than becoming ``None``; ``""`` is not a
    dispatcher login, so it is not a claim.
    """

    comments: list[Comment] = []
    for entry in entries:
        if isinstance(entry, str):
            comments.append(Comment(None, entry, None, None, None, None))
        elif isinstance(entry, dict):
            user = entry.get("user") if isinstance(entry.get("user"), dict) else {}
            login = entry.get("login")
            if login is None:
                login = (user or {}).get("login")
            raw_id = entry.get("id")
            try:
                comment_id = int(raw_id) if raw_id is not None else None
            except (TypeError, ValueError):
                comment_id = None
            comments.append(
                Comment(
                    "" if login is None else str(login),
                    str(entry.get("body") or ""),
                    _text(entry.get("created_at")),
                    comment_id,
                    _text(entry.get("updated_at")),
                    _editor_login(entry.get("editor")),
                )
            )
        else:
            parts = [part for part in entry] if isinstance(entry, (tuple, list)) else []
            login = parts[0] if parts else None
            body = parts[1] if len(parts) > 1 else ""
            raw_id = parts[3] if len(parts) > 3 else None
            try:
                comment_id = int(raw_id) if raw_id is not None else None
            except (TypeError, ValueError):
                comment_id = None
            comments.append(
                Comment(
                    "" if login is None else str(login),
                    str(body or ""),
                    _text(parts[2]) if len(parts) > 2 else None,
                    comment_id,
                    _text(parts[4]) if len(parts) > 4 else None,
                    _editor_login(parts[5]) if len(parts) > 5 else None,
                )
            )
    return comments


def _text(value: object) -> Optional[str]:
    """A ``created_at`` as a stripped string, or ``None`` when absent."""

    text = "" if value is None else str(value).strip()
    return text or None


def _names_head(head: str, named: "Sequence[str]") -> bool:
    """Whether *head* is named by any token in *named* (short shas are prefixes)."""

    return any(head.startswith(token) for token in named)


#: GitHub reports whole seconds and both stamps can land in one second, so a
#: difference of up to two seconds is still "never edited". Anything larger, or
#: a non-null GraphQL ``editor``, is a rewrite.
IMMUTABLE_TOLERANCE_SECONDS = 2


def _edit_failure(comment: Comment, head: str) -> Optional[str]:
    """Why an edited claim at *head* cannot authorise a verdict, or ``None``.

    A claim is "I am taking this seat"; if its text can be rewritten in place,
    the account that signs verdicts can rewrite the digest of a dispatcher claim
    and then sign a PASS against its own edit (#749). The rule is fail-closed for
    every editor, including the author: an edit invalidates that claim, and the
    remedy is a fresh, untouched claim. A different, unedited claim at the same
    head can still bind, so a stale edited comment never blocks a re-claim.
    """

    author = comment.login or "unknown"
    created = comment.created_at or "unknown"
    updated = comment.updated_at or "unknown"
    if comment.editor:
        return (
            f"seat: the claim at {head[:7]} by {author} was edited by "
            f"{comment.editor} (created {created}, updated {updated}); a claim "
            "must be immutable — delete it and post a fresh claim"
        )
    if comment.updated_at is None:
        if comment.created_at is None:
            # The ordering rule already refuses a claim with no created_at; let
            # it own that message instead of reporting a second missing field.
            return None
        return (
            f"seat: the claim at {head[:7]} by {author} has no updated_at, so "
            "the gate cannot prove it was never edited; post a fresh claim and "
            "do not edit it"
        )
    created_at = instant(comment.created_at)
    updated_at = instant(comment.updated_at)
    if created_at is None or updated_at is None:
        return (
            f"seat: the claim at {head[:7]} by {author} has an unreadable "
            f"timestamp (created {created}, updated {updated}); an unprovable "
            "claim cannot authorise a verdict"
        )
    delta = (updated_at - created_at).total_seconds()
    if abs(delta) > IMMUTABLE_TOLERANCE_SECONDS:
        return (
            f"seat: the claim at {head[:7]} by {author} was edited (created "
            f"{created}, updated {updated}); a claim must be immutable — delete "
            "it and post a fresh claim"
        )
    return None


def _published_links(
    body: str,
) -> list[tuple[Optional[str], tuple[str, ...], str]]:
    """``(seat, heads, digest)`` from a review account's publication, or ``[]``.

    A publication is any comment the review account authored (the caller checks
    the author) that carries exactly one digest. The digest is a bare
    ``Seat-token-sha256: <64 hex>`` line anywhere in the body — prose before it,
    around it, or a fence after it does not matter — and a backticked mention is
    still read so the #671 shape keeps minting. The head is named in the prose,
    or by an optional ``claim:`` line; when that line is present it alone binds
    the publication, so it must name the head being minted. The seat is the
    claim's label when there is a claim line, else a known ``Written-by:``
    trailer; a publication that names no seat applies to the requested one.

    Duplicates are not evidence: two bare digest lines, or two different digest
    values, make the comment publish nothing. A fenced digest counts when the
    comment around it names the head, because that is how #652 published.
    """

    text = body or ""
    lines = [line.strip() for line in text.splitlines()]
    bare = [match for line in lines if (match := TOKEN_HASH_RE.match(line))]
    mentions = [match.group("value").lower() for match in PUBLISHED_HASH_RE.finditer(text)]
    if not bare and not mentions:
        return []
    values = {match.group("value").lower() for match in bare} | set(mentions)
    if len(values) != 1 or len(bare) > 1:
        return []
    digest = next(iter(values))
    claims = [match for line in lines if (match := CLAIM_RE.match(line))]
    claim_heads = {match.group("head").lower() for match in claims}
    claim_seats = {match.group("seat").strip() for match in claims}
    if len(claim_heads) > 1 or len(claim_seats) > 1:
        return []
    if claims:
        return [(claims[0].group("seat").strip(), (claims[0].group("head").lower(),), digest)]
    trailers = [
        match.group("value") for line in lines if (match := WRITTEN_BY_RE.match(line))
    ]
    known = {name.casefold(): name for name in REVIEWER_SEATS}
    seat = known.get(trailers[-1].strip().casefold()) if trailers else None
    if seat is None:
        # The #652 publication names the seat in prose rather than in a trailer;
        # a known seat name is the only part of the prose that is evidence.
        seat = next(
            (name for name in REVIEWER_SEATS if name.casefold() in text.casefold()),
            None,
        )
    heads = tuple(
        dict.fromkeys(match.group(0).lower() for match in PUBLISHED_HEAD_RE.finditer(text))
    )
    return [(seat, heads, digest)]


def mint(
    head: str,
    seat: str,
    digest: str,
    comments: "Sequence[object]",
    *,
    session: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """The claim a seat-published digest authorizes, or why it is refused (#656).

    Forward-only: old-order claims still verify as before.
    """

    wanted = seat.strip()
    wanted = next((n for n in REVIEWER_SEATS if n.casefold() == wanted.casefold()), wanted)
    head, digest = head.strip().lower(), digest.strip().lower()
    rows = _as_comments(comments)
    published = [
        link
        for row in rows
        if row.login and row.login.strip().casefold() in SEAT_PUBLISHING_LOGINS
        for link in _published_links(row.body)
    ]
    mine = [
        link
        for link in published
        if link[0] is None or link[0].casefold() == wanted.casefold()
    ]
    at_head = [link for link in mine if _names_head(head, link[1])]
    seen = {link[2] for link in at_head}
    if len(seen) > 1:
        return None, (
            f"seat: the review account published {len(seen)} digests for {wanted} "
            f"at {head} ({', '.join(sorted(seen))}); duplicate publications are "
            "refused — one seat and head carry one digest"
        )
    if digest in seen:
        lines = [f"claim: {wanted} at {head}", f"Seat-token-sha256: {digest}"]
        if session:
            lines.append(f"session: {session.strip()}")
        return "\n".join(lines), None
    if at_head:
        return None, f"seat: no seat-published digest `{digest}` for {wanted} at {head}; published {', '.join(sorted(seen))}"
    if mine:
        heads = ", ".join(sorted({head_token for link in mine for head_token in link[1]}))
        return None, f"seat: no seat-published digest for {wanted} at {head}; published at {heads} — one head only"
    dispatcher = [
        row.login
        for row in rows
        if row.login
        and row.login.strip().casefold() in DISPATCHER_LOGINS
        and _published_links(row.body)
    ]
    note = (
        f"; {_logins(set(dispatcher))} published a digest, but only "
        f"the review account ({_logins(SEAT_PUBLISHING_LOGINS)}) may publish one"
        if dispatcher
        else ""
    )
    return None, (
        f"seat: no seat-published digest at this head for {wanted} at {head} — a "
        "claim must carry a digest a seat published first, or no verdict can "
        f"ever satisfy it{note}"
    )


def _ordering_failure(
    at_head: "list[tuple[Claim, Optional[str]]]",
    verdict_at: Optional[str],
    head: str,
) -> Optional[str]:
    """The named reason a claim does not precede its verdict, or ``None``.

    Two refusals, both mechanical, both reviewer-side to fix:

    * a claim whose ``created_at`` is missing when it came from a real login —
      the API always reports it, so a claim without one cannot be shown to
      predate anything, and "unknown" must not read as "early enough";
    * a claim strictly later than the verdict it authorizes. Equal timestamps
      pass: GitHub reports whole seconds and both comments can land in one.

    The operator CLI's bare bodies (``author is None``) carry no time because
    they are files, not comments; that path is exempt and its behaviour stays
    exactly as it was.
    """

    when = instant(verdict_at)
    for claim, author in at_head:
        claim_at = instant(claim.created_at)
        name = f"comment by {author}" if author else "operator-supplied claim"
        if claim_at is None:
            if author is None:
                continue
            return (
                f"seat: the claim at {head[:7]} from {name} has no created_at, so "
                "the gate cannot tell whether it predates the verdict; a claim "
                "must be a comment the API timestamps"
            )
        if when is None:
            return (
                f"seat: the verdict has no submitted_at, so the claim at "
                f"{head[:7]} from {name} (created {claim.created_at}) cannot be "
                "shown to precede it; the gate needs the verdict's timestamp"
            )
        if claim_at > when:
            return (
                f"seat: the claim at {head[:7]} from {name} was created "
                f"{claim.created_at}, after the verdict was submitted "
                f"{verdict_at}; a claim says 'I am taking this seat' and must "
                "exist before the PASS it authorizes. Post the claim first, then "
                "the verdict"
            )
    return None


def _publication_failure(
    at_head: "list[tuple[Claim, Optional[str]]]",
    claim_comments: "Sequence[object]",
    head: str,
    digest: str,
) -> Optional[str]:
    """The named reason the claim's digest has no review-account publication.

    A claim is only as good as the publication it was minted from. The review
    account must have posted the digest for this head before the claim can bind
    a verdict; otherwise a hand-typed #652-style claim would still verify.

    The only exempt path is the operator's local file, where *every* entry is a
    bare body and nothing is attributable. Branching on "any claim has no
    author" let a single unattributed row exempt the whole head: post a claim,
    delete the account, and an attributed hand-typed claim for the same head and
    digest verified without any publication (#703). An API row is always
    structured, and ``_as_comments`` maps a row with no login to ``""`` rather
    than ``None``; only a bare body produces an author-less claim. So "all
    entries are bare strings" is exactly the operator path, and any mixed or
    structured list goes through the publication check.
    """

    if claim_comments and all(isinstance(entry, str) for entry in claim_comments):
        return None
    seats = {claim.seat for claim, _ in at_head}
    publications = [
        link
        for row in _as_comments(claim_comments)
        if row.login and row.login.strip().casefold() in SEAT_PUBLISHING_LOGINS
        for link in _published_links(row.body)
    ]
    matching = [
        link
        for link in publications
        if _names_head(head, link[1])
        and (
            link[0] is None
            or any(link[0].casefold() == seat.casefold() for seat in seats)
        )
    ]
    seen = {link[2] for link in matching}
    if len(seen) > 1:
        return (
            f"seat: the review account published {len(seen)} digests for the "
            f"claim at {head} ({', '.join(sorted(seen))}); duplicates are "
            "refused — one seat and head carry one digest"
        )
    if digest in seen:
        return None
    seat = at_head[0][0].seat
    logins = _logins(SEAT_PUBLISHING_LOGINS)
    if matching:
        return (
            f"seat: the claim at {head} for {seat} carries "
            f"Seat-token-sha256: {digest}, but the review account ({logins}) "
            f"published {', '.join(sorted(seen))} for this head — this digest "
            "was never published by the review account for this head, so the "
            "claim cannot bind a verdict"
        )
    elsewhere = sorted(
        {
            token
            for link in publications
            for token in link[1]
            if not head.startswith(token)
        }
    )
    where = f" at {', '.join(elsewhere)}" if elsewhere else ""
    return (
        f"seat: no digest for the claim at {head} for {seat} was ever published "
        f"by the review account ({logins}); it published none for this head"
        f"{where}. The claim carries Seat-token-sha256: {digest}, which has no "
        "publication from the review account at this head; a claim minted "
        "before its digest was published cannot bind a verdict"
    )


def verify(
    claim_comments: "Sequence[object]",
    verdict_body: str,
    head: str,
    *,
    verdict_at: Optional[str] = None,
    live_sessions: Optional[Sequence[str]] = None,
) -> tuple[Optional[str], str]:
    """Return ``(seat, message)``; a ``None`` seat means the verdict is refused.

    ``claim_comments`` are the PR's issue comments as ``(login, body,
    created_at)`` triples (or ``{"login", "body", "created_at"}`` dicts, or bare
    bodies from the operator CLI). Only a claim written by a dispatcher login is
    read: anyone can post a claim-shaped comment on a public PR, and one of
    those must not be able to refuse a merge.

    ``verdict_at`` is when the verdict was submitted (a review's
    ``submitted_at``, a comment verdict's ``created_at``). A claim is "I am
    taking this seat" and a verdict is "I am done", so a claim posted strictly
    after its verdict is refused instead of authorizing it (#545): without this,
    a PASS could be made legitimate by posting a claim afterwards. Two
    timestamps equal on the second are accepted, because GitHub reports whole
    seconds and there is no finer evidence to appeal to.
    """

    token, error = parse_verdict(verdict_body)
    if error is not None:
        return None, error
    assert token is not None  # parse_verdict returns a token or an error

    claims: list[tuple[Claim, Optional[str]]] = []
    edited_at_head: list[str] = []
    legacy = 0
    ignored: list[str] = []
    for comment in _as_comments(claim_comments):
        author, body = comment.login, comment.body
        claim, claim_error = parse_claim(
            body, author=author, created_at=comment.created_at
        )
        if claim_error is not None:
            return None, claim_error
        if claim is not None:
            if claim.head == head:
                edit_error = _edit_failure(comment, head)
                if edit_error is not None:
                    # The edited claim cannot bind; a different untouched claim
                    # at this head still can (#749 AC3).
                    edited_at_head.append(edit_error)
                    continue
            claims.append((claim, author))
        elif author is None or author.strip().casefold() in DISPATCHER_LOGINS:
            if is_legacy_claim(body):
                legacy += 1
                match = _claim_line(body)
                if match is not None and match.group("head").lower() == head:
                    edit_error = _edit_failure(comment, head)
                    if edit_error is not None:
                        # AC2(a): the edit removed the digest line. The comment
                        # still names a claim, so it is not a harmless legacy
                        # comment; it is a rewritten one.
                        edited_at_head.append(edit_error)
        elif _claim_line(body) is not None:
            # A correctly shaped claim from the review account (or anyone else)
            # is ignored by design, but silence is what made the operator post
            # the same comment twice (#538/#548). Name it when it is the reason
            # no claim matched.
            shown = "?" if comment.id is None else str(comment.id)
            logins = ", ".join(sorted(DISPATCHER_LOGINS))
            ignored.append(
                f"claim comment {shown} by {author} ignored: only a dispatcher "
                f"login ({logins}) may claim"
            )

    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    matching = [pair for pair in claims if pair[0].token_sha256 == digest]
    if not matching:
        if edited_at_head and not any(claim.head == head for claim, _ in claims):
            return None, edited_at_head[0]
        if any(claim.head == head for claim, _ in claims):
            claimed = sorted(
                {claim.token_sha256 for claim, _ in claims if claim.head == head}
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
        if ignored:
            note += "; " + "; ".join(ignored)
        # Name the digest to post and where the existing claims sit. "No claim
        # comment" alone reads as "the reviewer forgot": twice in one afternoon
        # the claim existed at an older head, and the operator had to hash the
        # token by hand to discover the digest the gate wanted.
        stale = sorted({claim.head for claim, _ in claims})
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

    at_head = [pair for pair in matching if pair[0].head == head]
    if not at_head:
        return None, (
            f"seat: the token was issued for {matching[0][0].head}, not the current "
            f"head {head}; a token is void when the head moves"
        )

    ordering = _ordering_failure(at_head, verdict_at, head)
    if ordering is not None:
        return None, ordering

    session_note = ""
    session = at_head[0][0].session
    if session:
        if live_sessions is not None and session not in {
            str(entry) for entry in live_sessions
        }:
            return None, (
                f"seat: the claim at {head[:7]} names session {session!r}, but "
                "no live session has that id; a claim must resolve to a live "
                "session before it can bind a verdict"
            )
        if live_sessions is None:
            session_note = (
                f"; claim session {session} recorded (not resolved against a "
                "live-session list)"
            )
        else:
            session_note = f"; claim session {session} live"

    seats = sorted({claim.seat.casefold() for claim, _ in at_head})
    if len(seats) > 1:
        return None, (
            f"seat: the same token is claimed by {len(seats)} seats "
            f"({', '.join(seats)}); one token belongs to one seat"
        )
    seat = at_head[0][0].seat
    same_seat = [
        claim
        for claim, _ in claims
        if claim.head == head and claim.seat.casefold() == seat.casefold()
    ]
    hashes = {claim.token_sha256 for claim in same_seat}
    if len(hashes) > 1:
        return None, (
            f"seat: seat {seat} has {len(hashes)} Seat-token-sha256 values at "
            f"{head}; a second token for the same seat and head is refused"
        )
    publication = _publication_failure(at_head, claim_comments, head, digest)
    if publication is not None:
        return None, publication
    declared, declared_error = parse_reviewer(verdict_body)
    if declared_error is not None:
        return None, declared_error
    if declared is not None and declared.casefold() != seat.casefold():
        return None, (
            f"seat: the verdict declares `Reviewer: {declared}`, but the claim at "
            f"{head} is for {seat}; a PASS must be posted under the seat that "
            "claimed the head"
        )
    return seat, f"seat: PASS bound to {seat} at {head[:7]}{session_note}"


def mint_main(argv: Optional[list[str]] = None) -> int:
    """``mint``: print the claim for a seat-published digest; never post it."""

    parser = argparse.ArgumentParser(prog="seat_token.py mint")
    parser.add_argument("--head", required=True, help="the PR's current head sha")
    parser.add_argument("--seat", required=True, help="a reviewer seat name")
    parser.add_argument("--digest", required=True, help="sha256 of the seat's token")
    parser.add_argument(
        "--comments", required=True, help='JSON array of {"login","body"} comments'
    )
    parser.add_argument("--session", help="the DSH session taking the seat")
    args = parser.parse_args(argv)

    if not re.fullmatch(r"[0-9a-fA-F]{40}", args.head.strip()) or not re.fullmatch(r"[0-9a-fA-F]{64}", args.digest.strip()):
        print(f"seat: --head/--digest must be 40/64 hex, got {args.head!r} / {args.digest!r}", file=sys.stderr)
        return 2
    if not any(
        name.casefold() == args.seat.strip().casefold() for name in REVIEWER_SEATS
    ):
        print(f"seat: --seat must be one of {', '.join(REVIEWER_SEATS)}", file=sys.stderr)
        return 2
    try:
        claims = json.loads(Path(args.comments).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"seat: cannot read --comments: {error}", file=sys.stderr)
        return 2
    if not isinstance(claims, list):
        print("seat: --comments must be a JSON array", file=sys.stderr)
        return 2
    body, error = mint(args.head, args.seat, args.digest, claims, session=args.session)
    if error is not None:
        print(error, file=sys.stderr)
        return 1
    print(body)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    """CLI for the operator path: bodies are read from files, not arguments.

    A token must never reach an argv or a shell history. ``--claims`` is a JSON
    array of comment bodies; ``--verdict`` is a file holding the verdict body.
    """

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "mint":
        return mint_main(argv[1:])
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
