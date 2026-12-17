"""Require reviewer approval and a green tests-ok check before merge.

A live `security-block` outranks both: the machine veto must never degrade to
advice. The veto is visible in two forms — the `security-block` label, and a
blocking comment — and it is lifted only by a clearance written **after** the
block, and only a *structured* statement counts — never prose: a
`Security-block:`/`Security-clear:` first line, an HTML marker, or the
line-anchored production sentences (`Security: BLOCK at …`,
`Security: no blocker at …`).

Provenance decides who may lift: a clear from any login but the PR author's
lifts any block, while the author's login lifts only a block that same login
posted or one derived from the label. Under a single shared account that is the
only separable axis, and it is what lets the real #47 lift work without letting
an author launder another seat's block.

This is defence in depth, not the operative enforcement point: a comment or a
label change fires no `pull_request` event, so no run lands on the head and the
required contexts keep their previous conclusions. `scripts/merge-pr.sh`
therefore re-runs this module in `--veto-only` mode after it has read the cached
required checks and immediately before `gh pr merge`, so a live veto is re-read
even when the gate itself did not run.

The clearance row applies to the *effective* tier, not the declared label: the
changed paths are the floor (`RISK_FLOOR`), so editing an enforcement path
forces T2 however the PR labels itself (#409), and a T2/T3 label replaced by
`risk:T1` after the newest review on the live head is refused unless a row
covers that head.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

from review_gate import PaginationCapError, _api, _pages, evaluate

# Comments, timeline events and reviews are unbounded on GitHub; the gate keeps
# a bounded read so a required check cannot run up an unbounded API bill, but
# `_pages` probes the page after the cap and raises when rows remain, so a
# partial list is refused rather than read as complete. `/pulls/{n}/files` has
# a real API ceiling of 3000 files = 30 pages; the same probe makes a 3001st
# row an explicit refusal instead of a silent drop.
PAGE_CAP = 20
FILES_PAGE_CAP = 30

# Who may lift a veto by comment: an explicit, named set — never "anyone who is
# not the author" (public issue comments are writable by anyone) and never a
# default that fails open. The set is checked before the author branch, so an
# allowlisted login lifts any block, the author included when its login is in
# the set. An empty or unparseable value leaves only the author's bounded
# self-retraction (its own block or a label-derived one) and a human removing
# the label: it fails closed.
def _security_logins() -> frozenset[str]:
    raw = os.environ.get("SECURITY_LOGINS", "HugoXK")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


SECURITY_LOGINS = _security_logins()
BLOCK_LABEL = "security-block"
CLEAR_MARKER = "security-clear"
BLOCK_MARKER = "security-block"

# A veto or a lift is a *structured* statement, never prose. A verdict comment
# that merely discusses the markers must not block a PR permanently: with one
# shared login there is no recovery path for a prose block, which is
# fail-closed-to-a-wedge rather than fail-closed.
#
# Accepted forms, on a first non-empty line or as an HTML comment:
#   Security-block: …        Security-clear: …
#   <!-- security-block -->  <!-- security-clear -->
#   Security: BLOCK at …     Security: no blocker at …
# The last pair is what the seats actually wrote in production (#47 comments
# 7247909044 and 7248008483); it is line-anchored, so quoting it in prose or in
# a blockquote does not fire.
BLOCK_HTML = "<!-- security-block -->"
CLEAR_HTML = "<!-- security-clear -->"
BLOCK_HEADER_RE = re.compile(r"^security-block:", re.IGNORECASE)
CLEAR_HEADER_RE = re.compile(r"^security-clear:", re.IGNORECASE)
BLOCK_SENTENCE_RE = re.compile(r"^security:\s*block\s+at\b", re.IGNORECASE)
CLEAR_SENTENCE_RE = re.compile(r"^security:\s*no\s+blocker\s+at\b", re.IGNORECASE)

FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
# "Security-clear: not valid" is a denial, not a lift.
# A T2/T3 clearance row: the line-anchored production sentence with the full
# 40-character head. Only a first-class comment line counts, so a marker
# (`<!-- security-clear -->`) or the header (`Security-clear:`) lifts a veto but
# cannot satisfy the row: neither can name a head.
SECURITY_ROW_RE = re.compile(r"^security:\s*no\s+blocker\s+at\s+([0-9A-Za-z]+)\b", re.IGNORECASE)
ROW_HEAD_LEN = 40
# A row is evidence, not a ritual (#876). A 65-byte comment holding only the
# sentence satisfied the leg: nothing checked that its author read the diff. The
# head token still decides *which* head a row covers; this floor decides whether
# the comment is a row at all — a substantive body that names at least one
# concrete path from the tree. Sized below every genuine row on live heads
# (smallest 1,066 bytes) and far above the bare sentence (65).
ROW_MIN_BODY = 400
ROW_PATH_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:py|md|ya?ml|toml|json|sh|ts|js|css|html|txt|cfg|ini)(?::\d+)?"
)

# The comment shapes that can change a veto or a row, and therefore the only
# ones that may spend a re-run (#454). Built from the patterns above so the
# workflow cannot drift into a second, looser copy: `security: no blocker at …`
# and `security: block at …` (line-anchored) and the `Security-clear:` header.
COMMENT_TRIGGER_RE = re.compile(
    "|".join(
        (
            BLOCK_SENTENCE_RE.pattern,
            CLEAR_SENTENCE_RE.pattern,
            CLEAR_HEADER_RE.pattern,
        )
    ),
    re.IGNORECASE,
)
TIERED = frozenset({"risk:T2", "risk:T3"})
TIER_RANK = {"risk:T1": 1, "risk:T2": 2, "risk:T3": 3}
FLOOR_TIER = 2

# The risk tier is not the author's word alone (#409). A change to one of these
# paths forces at least T2 whatever the label says, because these are the
# enforcement points themselves: editing the gate, the workflow that runs it,
# the merge script, the CODEOWNERS that names the approvers, or a gate test that
# would have to be weakened to hide a regression must not merge as T1. #403 is
# the regression: it edited `merge_gate.py`, `review_gate.py`, `ci.yml` and
# `merge-pr.sh` under `risk:T1` and merged without a row.
#
# Globs, not an enumerated file list: a new gate module, workflow or gate test
# must default to T2 rather than stay exempt until someone remembers to add it.
# Additions to this table only ever raise the floor.
RISK_FLOOR: tuple[str, ...] = (
    ".github/scripts/**",
    ".github/workflows/**",
    "scripts/merge-pr.sh",
    "scripts/merge_gate_status.py",
    "scripts/check-verdict.py",
    "scripts/mcp_skip_baseline.py",
    "scripts/secret_canary.sh",
    ".github/CODEOWNERS",
    "Makefile",
    "tests/test_security_row.py",
    "tests/test_ci_required_checks.py",
    "tests/test_ci_mcp_coverage.py",
    "tests/test_merge_gate_*.py",
    "tests/test_review_gate*.py",
    "tests/test_check_verdict*.py",
)

NEGATED_AFTER_RE = re.compile(
    r"security-clear[^.;!?\n]{0,40}?\b(?:not|never|isn't|wasn't|doesn't|"
    r"won't|invalid|denied|pending|await\w*)\b",
    re.IGNORECASE,
)


def _lines(body: str) -> list[str]:
    """Claim-bearing lines: fences dropped, blockquotes ignored, code blanked."""

    text = FENCE_RE.sub("\n", body or "")
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(">"):
            continue
        line = INLINE_CODE_RE.sub(" ", line).strip()
        if line:
            lines.append(line)
    return lines


def _claims_block(body: str) -> bool:
    for index, line in enumerate(_lines(body)):
        lowered = line.lower()
        if BLOCK_HTML in lowered or BLOCK_SENTENCE_RE.match(line):
            return True
        if index == 0 and BLOCK_HEADER_RE.match(line):
            return True
    return False


def _mentions_block(body: str) -> bool:
    """Block claim on any line, including a `Security-block:` header below line 1."""

    for line in _lines(body):
        lowered = line.lower()
        if (
            BLOCK_HTML in lowered
            or BLOCK_SENTENCE_RE.match(line)
            or BLOCK_HEADER_RE.match(line)
        ):
            return True
    return False


def _claims_clear(body: str) -> bool:
    # A comment that asserts both a block and a clearance is ambiguous: it is
    # quoting one of them. Treat it as a block claim (fail closed), not a clear.
    if _mentions_block(body):
        return False
    for index, line in enumerate(_lines(body)):
        lowered = line.lower()
        if CLEAR_HTML in lowered:
            return True
        if CLEAR_SENTENCE_RE.match(line) and not NEGATED_AFTER_RE.search(line):
            return True
        if index == 0 and CLEAR_HEADER_RE.match(line) and not NEGATED_AFTER_RE.search(line):
            return True
    return False


def _timeline(pr_number: str) -> list[dict[str, Any]]:
    """Every timeline event, following pagination up to ``PAGE_CAP`` pages.

    The `labeled` event that carries a veto's timestamp is not necessarily on the
    first page: on a busy PR it can be hundreds of events back. Reading only page
    one would make a present label look timestamp-less. A full cap with rows
    after it raises ``PaginationCapError`` (``_pages``) so a hidden event fails
    closed instead of reading as absent.
    """

    return _pages(_api, f"/issues/{pr_number}/timeline", cap=PAGE_CAP)


def _comments(pr_number: str) -> list[dict[str, Any]]:
    """Every issue comment, following pagination up to ``PAGE_CAP`` pages.

    Same reason as the timeline: a block written on page two would otherwise be
    invisible, which is fail-open — the one direction a veto must never fail.
    A cap reached with a non-empty next page raises ``PaginationCapError``.
    """

    return _pages(_api, f"/issues/{pr_number}/comments", cap=PAGE_CAP)


def _stamp(row: dict[str, Any]) -> str:
    return str(row.get("created_at") or row.get("submitted_at") or "")


def _tier_name(rank: int) -> str:
    return f"T{rank}" if rank else "none"


def path_matches(path: str, pattern: str) -> bool:
    """Repo-root-relative, case-sensitive floor match (#409 AC5).

    A `**` pattern and a pattern ending in `/` cover the whole subtree at any
    depth; a pattern containing `*` or `?` is matched as a filename glob, so a
    whole family (every `tests/test_merge_gate_*.py`) is floored by construction
    rather than by remembering to append each new file; every other entry is one
    exact path. Unknown paths simply do not match: the floor is a lower bound,
    so a path the table cannot classify can never lower a tier.
    """

    if pattern.endswith("/**"):
        prefix = pattern[:-3]
        return path == prefix or path.startswith(prefix + "/")
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern


def declared_tier(labels: Any) -> tuple[int, Optional[str]]:
    """The author's declared rank and the label that carries it (0 when absent)."""

    ranked = [(TIER_RANK[name], name) for name in labels if name in TIER_RANK]
    if not ranked:
        return 0, None
    rank, name = max(ranked)
    return rank, name


def path_floor(paths: Any) -> tuple[int, Optional[str]]:
    """The floor raised by the changed paths, and one deterministic path that did."""

    raised = sorted(
        path for path in set(paths) if any(path_matches(path, rule) for rule in RISK_FLOOR)
    )
    if not raised:
        return 0, None
    return FLOOR_TIER, raised[0]


def changed_paths(pr_number: str) -> list[str]:
    """Every changed path, both sides of a rename, following pagination.

    A rename has to count on the old path as well as the new one or moving a
    floor file out of the way would launder the change. A delete still reports
    its `filename`, so it is covered by the same read. The files endpoint holds
    up to 3000 files (30 pages); a full 30th page with rows after it raises
    ``PaginationCapError`` rather than dropping a floor path that sits past it.
    """

    paths: list[str] = []
    for row in _pages(_api, f"/pulls/{pr_number}/files", cap=FILES_PAGE_CAP):
        for key in ("filename", "previous_filename"):
            value = row.get(key)
            if value:
                paths.append(str(value))
    return paths


def _reviews(pr_number: str) -> list[dict[str, Any]]:
    """Every review, following pagination (same cap as the timeline)."""

    return _pages(_api, f"/pulls/{pr_number}/reviews", cap=PAGE_CAP)


def _row_body_problem(body: str) -> Optional[str]:
    """Why a matching comment is not evidence, or ``None`` when it is (#876).

    The sentence is line-anchored and quotes cannot fire it, but on its own it
    only names a head: a 65-byte comment with no read, no path and no command
    satisfied the last independent check on a diff. This predicate is about the
    comment, never about the token — `_row_covers()` still matches the head.
    """

    text = (body or "").strip()
    size = len(text.encode("utf-8"))
    if size < ROW_MIN_BODY:
        return f"body is {size} bytes, below the {ROW_MIN_BODY}-byte floor"
    if not ROW_PATH_RE.search(text):
        return "body names no concrete path from the diff"
    return None


def _security_rows(
    pr_number: str,
) -> tuple[list[tuple[str, Any, str]], list[tuple[Any, str, str]]]:
    """Parsed clearance rows and the matching comments that were refused.

    Rows are ``(created_at, comment id, sha token)``; ignored entries are
    ``(comment id, token, reason)``. A refused comment is kept so the gate can
    say *why* a head it names still has no row, instead of reporting "missing"
    and hiding a row that was posted but carried no evidence.
    """

    rows: list[tuple[str, Any, str]] = []
    ignored: list[tuple[Any, str, str]] = []
    for comment in _comments(pr_number):
        login = comment.get("user", {}).get("login")
        if login not in SECURITY_LOGINS:
            continue
        body = comment.get("body") or ""
        problem = _row_body_problem(body)
        for line in _lines(body):
            match = SECURITY_ROW_RE.match(line)
            if not match:
                continue
            token = match.group(1)
            if problem is None:
                rows.append(
                    (str(comment.get("created_at") or ""), comment.get("id"), token)
                )
            else:
                ignored.append((comment.get("id"), token, problem))
    return rows, ignored


def _row_covers(rows: Any, head: str) -> bool:
    return any(
        len(token) == ROW_HEAD_LEN and token.lower() == head.lower()
        for _at, _comment_id, token in rows
    )


def _flip_after_review(pr_number: str, head: str) -> Optional[tuple[str, str]]:
    """Timestamps when a T2/T3 label was replaced by `risk:T1` after review.

    Braces guard (#409 AC3b). The floor only covers fixed paths; for every other
    diff the tier is still author-writable, so a `core/janus/**` change could be
    declared `risk:T1`. Returns ``(newest review on head, relabel stamp)`` only
    when a T2/T3 was unlabeled, a later `risk:T1` was applied, and that relabel
    is newer than the newest review on the *live* head. A review on an older
    head pins nothing; a row at the live head is checked by the caller.

    The unlabel and the relabel are ordered by their **position in the
    timeline**, not by `created_at`: GitHub stamps have second granularity and a
    scripted unlabel+relabel lands in the same second, so a strict stamp
    comparison returns no flip exactly when the evasion is scripted (#428 F1).
    The review comparison keeps stamps but treats an equal second as a flip: a
    false positive costs one row, a false negative costs the brace.
    """

    events = _timeline(pr_number)
    downgrades = [
        index
        for index, event in enumerate(events)
        if event.get("event") == "unlabeled"
        and (event.get("label") or {}).get("name") in TIERED
    ]
    if not downgrades:
        return None
    last_downgrade = max(downgrades)
    relabels = [
        index
        for index, event in enumerate(events)
        if index > last_downgrade
        and event.get("event") == "labeled"
        and (event.get("label") or {}).get("name") == "risk:T1"
    ]
    if not relabels:
        return None
    newest_relabel = _stamp(events[max(relabels)])
    head_reviews = [row for row in _reviews(pr_number) if row.get("commit_id") == head]
    if not head_reviews:
        return None
    newest_review = max(_stamp(row) for row in head_reviews)
    if newest_relabel < newest_review:
        return None
    return newest_review, newest_relabel


def _flip_detail(head: str, flip: tuple[str, str]) -> str:
    reviewed_at, relabelled_at = flip
    return (
        f"security tier: {head} was reviewed at {reviewed_at}, then risk:T1 was "
        f"applied at {relabelled_at} over a risk:T2/T3 label — the path floor "
        "does not cover this diff, so the lower tier is not accepted without a "
        "Security row"
    )


def _labelled_block_at(pr_number: str) -> Optional[str]:
    """Timestamp of the most recent `security-block` label event, if any."""

    times = [
        _stamp(event)
        for event in _timeline(pr_number)
        if event.get("event") == "labeled"
        and (event.get("label") or {}).get("name") == BLOCK_LABEL
    ]
    return max(times) if times else None


def security_veto(pr_number: str, author: str) -> Optional[str]:
    """Return the veto reason, failing closed when a paginated read is capped."""

    try:
        return _security_veto(pr_number, author)
    except PaginationCapError as exc:
        return f"security veto stands: {exc}"


def _security_veto(pr_number: str, author: str) -> Optional[str]:
    """Return a reason string when a live security block stands, else ``None``.

    Two independent sources feed it: the label (with its own timestamp) and
    structured block comments. The newest blocking signal decides.

    Clearance has two channels, and both are bounded. `SECURITY_LOGINS` is the
    allowlist and it is tested first: an allowlisted login lifts any block,
    including one another login posted, and including the author's own when the
    author's login is itself allowlisted (the default, ``HugoXK``). An empty
    allowlist leaves only the author-only channel and human label removal — a
    login in neither channel lifts nothing — so a missing configuration fails
    closed instead of open. The author-only channel is for logins outside the
    allowlist: it lifts a block the same login posted, or one derived from the
    label, and never a block an allowlisted identity posted.

    Fail-closed governs missing and ambiguous data: a `security-block` label
    whose `labeled` event cannot be located still blocks; a comment naming both
    a block and a clearance is quoting one, not lifting it, so it is not
    clearance; and a mention that denies clearance ("not cleared", "no
    security-clear") does not join the list either.
    """

    pull = _api(f"/pulls/{pr_number}")
    labels = {label.get("name") for label in pull.get("labels") or []}
    label_at = _labelled_block_at(pr_number) if BLOCK_LABEL in labels else None

    comments = _comments(pr_number)

    # Every structured clearance is collected; who it belongs to is decided by
    # `eligible()` below, so an unknown login's clear is a recorded no-op rather
    # than an absent one.
    clears = [
        (_stamp(comment), comment.get("user", {}).get("login"))
        for comment in comments
        if _claims_clear(comment.get("body") or "")
    ]

    def cleared_after(stamp: Optional[str], block_login: Optional[str] = None) -> bool:
        """Who may lift: the allowlist first, then the author's bounded retraction.

        Two channels. An allowlisted login lifts any block — including a block
        another login posted — because otherwise a comment-sourced block from a
        reviewer or a stranger could never be lifted once the seat shares the
        author's login, and a comment block has no label to remove. The author
        channel exists for logins the allowlist does not name: it lifts only a
        block it posted itself or one derived from the label (the `#47`
        anti-wedge path), never an allowlisted identity's block. A login in
        neither channel is a no-op, and an empty allowlist leaves only the
        author channel and human label removal: it fails closed rather than
        open.
        """

        def eligible(login: Optional[str]) -> bool:
            # The allowlist is tested FIRST. Testing the author branch first
            # makes the allowlist unreachable whenever the seat and the author
            # share a login — which they do here — so a block from another
            # login (a reviewer, or a passer-by's HTML marker) could never be
            # lifted: fail-closed to a wedge, with no label to remove for a
            # comment-sourced block.
            if login in SECURITY_LOGINS:
                return True
            if login == author:
                # The author is a separate bounded channel for logins the
                # allowlist does not name: it retracts its own block or a
                # label-derived one, never a block an allowlisted identity
                # posted.
                return block_login is None or block_login == author
            return False

        stamps = [at for at, login in clears if eligible(login)]
        if not stamps:
            return False
        if stamp is None:
            return True
        return max(stamps) > stamp

    if BLOCK_LABEL in labels and label_at is None:
        return (
            f"{BLOCK_LABEL} label is set but its `labeled` timeline event could "
            "not be located; failing closed"
        )

    if label_at is not None and not cleared_after(label_at):
        return f"{BLOCK_LABEL} label is set and no {CLEAR_MARKER} comment follows it"

    blocking: Optional[tuple[str, str, Optional[str]]] = None
    for comment in comments:
        login = comment.get("user", {}).get("login")
        if not _claims_block(comment.get("body") or ""):
            continue
        stamp = _stamp(comment)
        # A blocking comment is never cancelled here: clearance is only ever the
        # `clears` list above. Letting a comment that mentions both markers
        # reset `blocking` is what let any third party self-lift at 3e030459.
        if blocking is None or stamp >= blocking[0]:
            blocking = (stamp, (comment.get("body") or "").strip()[:160], login)

    if blocking is not None and not cleared_after(blocking[0], blocking[2]):
        return f"security veto stands: {blocking[1]}"

    return None


def security_row(pr_number: str) -> tuple[bool, str]:
    """Return the row verdict, refusing when a paginated read is capped."""

    try:
        return _security_row(pr_number)
    except PaginationCapError as exc:
        return False, str(exc)


def _security_row(pr_number: str) -> tuple[bool, str]:
    """Require a clearance row that names the live head for a tiered PR.

    The tier is ``max(declared label, floor(changed paths))`` (#409): a PR that
    edits an enforcement path cannot sit at T1 by labelling itself so, and when
    the floor exceeds the label the gate runs at the floor and the message says
    both numbers and the path that raised it. A declared T3 stays T3 — the floor
    is a lower bound, never a ceiling.

    Absence must not read as clearance: today ``security_veto()`` only refuses a
    live block, so a ``risk:T2`` PR with no row at all merges through the
    sanctioned path. The row is a comment line — ``Security: no blocker at
    <40-hex>`` — from a login in ``SECURITY_LOGINS``, parsed with ``_lines`` so a
    fenced or quoted copy never counts. A short sha is refused rather than
    prefix-matched, and a row bound to an older head is stale, not clearance.

    A row must also be evidence (#876): a bare 65-byte sentence names a head and
    proves nothing, so ``_row_body_problem()`` requires a substantive body that
    names at least one concrete path from the diff. A refused comment is named
    in the failure with its reason instead of disappearing into "missing".

    Ranking is by coverage, not recency (#699): a row that names the live head
    clears it however old its comment is, because an edit cannot move
    `created_at` and rebinding a row in place is the sanctioned way to move a
    clearance onto a new head. Only when no row covers the head does the newest
    row decide the refusal, so a later stale row can no longer shadow a
    clearance that does name the head.

    The timeline braces (AC3b) cover what the floor cannot see: a T2/T3 label
    removed and replaced by ``risk:T1`` after the newest review on the live head.
    That path is only consulted when the computed tier is below T2 — at T2 the
    row is required anyway, so reading the timeline would add cost and no
    enforcement.
    """

    pull = _api(f"/pulls/{pr_number}")
    head = pull["head"]["sha"]
    labels = {label.get("name") for label in pull.get("labels") or []}
    declared_rank, declared_label = declared_tier(labels)
    floor_rank, floor_path = path_floor(changed_paths(pr_number))
    effective = max(declared_rank, floor_rank)
    mismatch = (
        f"risk floor: {_tier_name(floor_rank)} > declared "
        f"{_tier_name(declared_rank)} ({floor_path})"
        if floor_rank > declared_rank
        else None
    )

    rows: Optional[list[tuple[str, Any, str]]] = None
    ignored: list[tuple[Any, str, str]] = []
    downgrade: Optional[str] = None
    if effective < FLOOR_TIER:
        flip = _flip_after_review(pr_number, head)
        if flip is not None:
            effective = FLOOR_TIER
            downgrade = _flip_detail(head, flip)
    if effective < FLOOR_TIER:
        return True, "security row: not required"

    reasons = [reason for reason in (mismatch, downgrade) if reason]
    reason_text = f" ({'; '.join(reasons)})" if reasons else ""
    if rows is None:
        rows, ignored = _security_rows(pr_number)
    if not rows:
        expected = (
            "expected a first line `Security: no blocker at <40-hex>` from a login "
            "in SECURITY_LOGINS, in a comment with a substantive body that names "
            "at least one path from the diff"
        )
        if ignored:
            refused = "; ".join(
                f"comment {comment_id} at {token}: {problem}"
                for comment_id, token, problem in ignored
            )
            return False, (
                f"security row: ignored for head {head}{reason_text} — {refused}; "
                f"{expected}"
            )
        return False, f"security row: missing for head {head}{reason_text} — {expected}"

    rows.sort(key=lambda row: row[0], reverse=True)
    # #699: clearance is coverage of the head, not being the newest row. An edit
    # cannot move `created_at`, so a rebound row is always older than every row
    # posted after it; ranking by that stamp alone let a later stale row veto a
    # cleared head. The newest row that names this head is the one the gate line
    # reports, and only when nothing covers the head does the newest row speak.
    covering = [row for row in rows if _row_covers([row], head)]
    if covering:
        _stamp_value, comment_id, _token = covering[0]
        detail = f"security row: comment {comment_id} at {head}"
        if reasons:
            detail += f" — {'; '.join(reasons)}"
        return True, detail

    _stamp_value, comment_id, token = rows[0]
    if len(token) != ROW_HEAD_LEN:
        return False, (
            f"security row: {token} is not a full 40-character sha (head {head})"
            f"{reason_text}; prefix matching is refused"
        )
    return False, f"security row at {token}, head is {head}: stale clearance{reason_text}"


TESTS_OK = "tests-ok"


def tests_ok_state(head: str) -> tuple[str, str]:
    """The state of ``tests-ok`` on ``head``, in one API call (#689).

    Four states, because the release gate has to tell them apart: a run that
    does not exist is not the same as one still queued, and neither is a suite
    that finished red. The detail names the state it saw and the head it saw it
    on, so the refusal printed by the caller says which of the three it was.
    """

    checks = _api(f"/commits/{head}/check-runs?per_page=100")
    runs = [run for run in checks.get("check_runs", []) if run.get("name") == TESTS_OK]
    if not runs:
        return "missing", (
            f"tests-ok: missing on {head} — no check run named {TESTS_OK} exists; "
            "a release needs one green run on the tag commit"
        )
    # A re-run appends a newer check run to the same commit and the newest
    # attempt decides. Rank by the start stamp (completion as a fallback), and
    # put a run with no stamp at all last in ascending order but *first* under
    # ``max``: a queued re-run has neither stamp, and it must outrank the older
    # green run rather than be ignored. An empty list never reaches this line —
    # it returned `missing` above, which is why this ``max`` needs no default.
    def _order(run: dict[str, Any]) -> tuple[bool, str]:
        stamp = run.get("started_at") or run.get("completed_at")
        return stamp is None, str(stamp or "")

    latest = max(runs, key=_order)
    status = latest.get("status")
    conclusion = latest.get("conclusion")
    if status != "completed":
        return "pending", (
            f"tests-ok: pending on {head} — the run is {status} "
            f"(conclusion {conclusion}), not completed; a release waits for a "
            "finished run"
        )
    if conclusion != "success":
        return "failure", (
            f"tests-ok: failure on {head} — the run completed with conclusion "
            f"{conclusion}; a release refuses a suite that is not green"
        )
    return "success", f"tests-ok: success on {head}"


def _tests_ok(head: str) -> bool:
    return tests_ok_state(head)[0] == "success"


def _post(path: str) -> Any:
    """POST to the API with the job token; the runner has no guaranteed ``gh``."""

    repo = os.environ["GH_REPO"]
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GH_TOKEN is required")
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        data=b"",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "janus-merge-gate",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub API {exc.code}: {exc.reason}") from exc


def _comment_first_line(body: str) -> str:
    for line in body.splitlines():
        if line.strip():
            return line.strip()
    return ""


def rerun_from_comment() -> None:
    """Re-run the PR-attached merge-gate run after a Security row or block.

    The `issue_comment` event's `github.sha` is the default-branch tip and the
    payload has no `pull_requests` entry, so a check this run produced would land
    off the PR head and the required context would stay red forever. The only
    action that can move the PR's own check is a re-run of the `pull_request`
    run, which keeps its original `GITHUB_SHA` and `base.sha` (so a PR still
    cannot make its own gate pass).

    The trigger is an input channel on a public repo, so it is guarded twice:
    the commenter must be in `SECURITY_LOGINS`, and the first non-empty line must
    be one of the row/verdict shapes in `COMMENT_TRIGGER_RE`. Every failure names
    the condition that failed instead of exiting quietly.
    """

    pr_number = os.environ["PR"]
    login = os.environ.get("COMMENT_LOGIN", "")
    if login not in SECURITY_LOGINS:
        print(f"comment re-run: skipped; {login!r} is not in SECURITY_LOGINS")
        return
    first = _comment_first_line(os.environ.get("COMMENT_BODY", ""))
    if not COMMENT_TRIGGER_RE.match(first):
        print("comment re-run: skipped; the first line is not a security row")
        return

    head = _api(f"/pulls/{pr_number}")["head"]["sha"]
    listing = _api(
        f"/actions/workflows/merge-gate.yml/runs?head_sha={head}"
        "&event=pull_request&per_page=1"
    )
    runs = listing.get("workflow_runs") or []
    if not runs:
        raise SystemExit(f"comment re-run: no pull_request run exists for head {head}")
    selected = runs[0]
    if selected.get("head_sha") != head:
        raise SystemExit(
            f"comment re-run: run {selected.get('id')} has head "
            f"{selected.get('head_sha')}, not the resolved {head}"
        )
    run_id = selected.get("id")
    try:
        _post(f"/actions/runs/{run_id}/rerun")
    except RuntimeError as exc:
        raise SystemExit(
            f"comment re-run: the re-run API rejected run {run_id}: {exc}"
        ) from exc
    print(f"comment re-run: head {head}; run {run_id}; re-run accepted for PR {pr_number}")


def _veto_only_pr(argv: list[str]) -> Optional[str]:
    """Return the PR number for ``--veto-only``, or ``None`` for a normal run.

    The wrapper calls this mode *after* it has read the cached required checks
    and immediately before `gh pr merge`, so a veto posted after the gate last
    ran is re-read instead of trusting a stale green conclusion.
    """

    if "--veto-only" not in argv:
        return None
    try:
        index = argv.index("--pr")
        value = argv[index + 1]
    except (ValueError, IndexError):
        print("--veto-only requires --pr <number>", file=sys.stderr)
        sys.exit(1)
    if not value.isdigit() or int(value) < 1:
        print(f"--pr must be a positive PR number, got {value!r}", file=sys.stderr)
        sys.exit(1)
    return value


def main() -> None:
    argv = sys.argv[1:]
    if "--rerun-from-comment" in argv:
        rerun_from_comment()
        return
    # `release.yml` calls this before it publishes a tag: one read of the tag
    # commit's check runs, exited green only on `conclusion == "success"`. The
    # state names which of the three refusals fired.
    if "--tests-ok" in argv:
        index = argv.index("--tests-ok")
        if index + 1 >= len(argv):
            print("usage: merge_gate.py --tests-ok <sha>", file=sys.stderr)
            sys.exit(2)
        state, detail = tests_ok_state(argv[index + 1])
        print(detail)
        sys.exit(0 if state == "success" else 1)
    veto_pr = _veto_only_pr(argv)
    # The no-argument path *is* the required check, so the clearance row is not
    # optional there: a `risk:T2` PR with no row must go red on the check, not
    # rely on an operator passing a flag. `--require-security-row` stays accepted
    # because `scripts/merge-pr.sh` passes it, and `--veto-only` keeps the flag as
    # its only source so the wrapper's re-read is unchanged.
    require_row = "--require-security-row" in argv or veto_pr is None
    if veto_pr is not None:
        try:
            pull = _api(f"/pulls/{veto_pr}")
            veto = security_veto(veto_pr, pull["user"]["login"])
        except Exception as exc:  # noqa: BLE001 - a veto must fail closed
            print(f"merge veto: could not evaluate: {exc}", file=sys.stderr)
            sys.exit(1)
        if veto is not None:
            print(veto)
            sys.exit(1)
        if require_row:
            try:
                row_ok, row_detail = security_row(veto_pr)
            except Exception as exc:  # noqa: BLE001 - the row must fail closed
                print(f"security row: could not evaluate: {exc}", file=sys.stderr)
                sys.exit(1)
            print(row_detail)
            if not row_ok:
                sys.exit(1)
        print("merge veto: clear")
        return

    ok, detail = evaluate()
    if not ok:
        print(detail)
        sys.exit(1)

    pr_number = os.environ["PR"]
    pull = _api(f"/pulls/{pr_number}")
    head = pull["head"]["sha"]

    veto = security_veto(pr_number, pull["user"]["login"])
    if veto is not None:
        print(veto)
        sys.exit(1)

    if require_row:
        row_ok, row_detail = security_row(pr_number)
        print(row_detail)
        if not row_ok:
            sys.exit(1)

    if not _tests_ok(head):
        print(f"tests-ok is not green on {head[:7]}")
        sys.exit(1)

    print(f"merge gate: PASS on {head[:7]}")


if __name__ == "__main__":
    main()
