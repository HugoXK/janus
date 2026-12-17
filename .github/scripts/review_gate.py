"""Require a reviewer verdict bound to the pull request head.

The reviewer identity is separate from the developer identity:
  developer: HugoXK <ke.xu@zju.edu.cn>
  reviewer:  HugoXK-bot (hugo2001xk@gmail.com)

A verdict counts only when it names the **adjacent full 40-character head SHA**
on the same line as the verdict phrase. Two weaker bindings were removed:

* ``review.commit_id`` — GitHub re-attaches that field when the branch advances,
  so a review written at an old head reports the new head as its ``commit_id``
  (observed on janus #186 and fledge #1344);
* ``head[:7]`` appearing anywhere in a comment body — any prose quoting the
  short SHA satisfied it.

A verdict also has to prove which reviewer seat wrote it (#399): the claim
comment publishes ``Seat-token-sha256: <64 hex>`` for one seat and one head, the
verdict carries exactly one bare ``Seat-token: <32 hex>``, and the sha256 of that
token must equal the claim's hash at the verdict's head. ``Written-by:`` is a
human label, not an authorization; the one parser lives in ``seat_token.py`` so
this gate and the operator's check cannot drift into two implementations.

Fenced code blocks and ``>``-quoted lines are stripped before parsing, so a
verdict pasted into a quote or a fence does not count.

The script is read-only. It uses the GitHub API and never runs pull request code.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Optional

# The gate is run both as `python3 .github/scripts/review_gate.py` (cwd =
# .github/scripts, as the workflow does) and imported by path from tests, so the
# script directory is not always on sys.path.
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import seat_token  # noqa: E402  (same directory, after the sys.path bootstrap)

VERDICT_RE = re.compile(
    r"(?:^|\n)\s*(?:Verdict\s*:\s*)(PASS|REQUEST_CHANGES)\b",
    re.IGNORECASE,
)
SHA_AFTER_VERDICT_RE = re.compile(
    r"^[ \t]*(?:[-\u2013\u2014:;,]+[ \t]*)?"
    r"(?:(?:at|sha)[ \t]+|@[ \t]*)*"
    r"(?:[-\u2013\u2014:;,]+[ \t]*)?"
    r"[`*_(\[<]*[ \t]*([0-9a-fA-F]{7,})",
    re.IGNORECASE,
)
HEAD_LEN = 40


#: A verdict may cite ``path:line`` / ``path:line-line``; the line must exist at
#: the sha the verdict binds. Only the body that decided the gate is resolved.
REF_RE = re.compile(
    r"(?<![\w./:-])((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z]{1,5}):(\d+)(?:-(\d+))?"
)
REF_FAILURE_CAP = 10
_TREES: dict[str, list[str]] = {}


def _repo_path(path: str) -> bool:
    """Repo-relative, no scheme, no leading slash, no `..` segment."""

    return bool(path) and not path.startswith("/") and "://" not in path and ".." not in path.split("/")


def _tree_paths(head: str) -> Optional[list[str]]:
    """Every path at ``head``, once per process run; ``None`` when truncated."""

    if head in _TREES:
        return _TREES[head]
    try:
        payload = _api(f"/git/trees/{head}?recursive=1")
    except RuntimeError:
        return None
    if payload.get("truncated"):
        _TREES[head] = []
        return None
    paths = [row["path"] for row in payload.get("tree") or [] if row.get("type") == "blob"]
    _TREES[head] = paths
    return paths


def _contents(path: str, head: str) -> Optional[dict[str, Any]]:
    try:
        return _api(f"/contents/{path}?ref={head}")
    except RuntimeError as exc:
        if "404" in str(exc):
            return None
        raise


def _line_count(payload: dict[str, Any]) -> Optional[int]:
    if payload.get("encoding") != "base64" or "content" not in payload:
        return None
    import base64

    text = base64.b64decode(payload["content"]).decode("utf-8", "replace")
    return len(text.splitlines())


def _resolve(path: str, head: str) -> tuple[Optional[str], list[str]]:
    """Exact path first, then one unique trailing-component match."""

    if _contents(path, head) is not None:
        return path, []
    paths = _tree_paths(head)
    if paths is None:
        return None, []
    matches = [candidate for candidate in paths if candidate.endswith("/" + path) or candidate == path]
    if len(matches) == 1:
        return matches[0], []
    return None, matches


def check_refs(body: str, head: str) -> tuple[list[str], list[str]]:
    """Return (failures, notes) for every cited line that the sha cannot support."""

    failures: list[str] = []
    notes: list[str] = []
    for match in REF_RE.finditer(strip_noise(body or "")):
        path, start, end = match.group(1), int(match.group(2)), match.group(3)
        if not _repo_path(path):
            continue
        resolved, candidates = _resolve(path, head)
        cited = f"{path}:{start}" if end is None else f"{path}:{start}-{end}"
        if resolved is None:
            if candidates:
                failures.append(
                    f"ref {cited} -> ambiguous basename at {head}: "
                    + ", ".join(sorted(candidates))
                )
            else:
                failures.append(f"ref {cited} -> no such path at {head}")
            continue
        payload = _contents(resolved, head)
        length = _line_count(payload or {})
        if length is None:
            notes.append(f"ref {cited} -> not checked (too large)")
            continue
        stop = int(end) if end is not None else start
        if start < 1 or stop < start or stop > length:
            failures.append(
                f"ref {cited} -> {resolved} has {length} lines at {head}"
            )
    if len(failures) > REF_FAILURE_CAP:
        extra = len(failures) - REF_FAILURE_CAP
        failures = failures[:REF_FAILURE_CAP] + [f"(+{extra} more)"]
    return failures, notes


def _api(path: str) -> Any:
    repo = os.environ["GH_REPO"]
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GH_TOKEN is required")
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "janus-review-gate",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GitHub API {exc.code}: {exc.reason}") from exc


class PaginationCapError(RuntimeError):
    """A bounded read hit its page cap while the next page still had rows."""


def _pages(api: Any, path: str, *, cap: int) -> list[dict[str, Any]]:
    """Read every page of ``path`` up to ``cap`` full pages.

    A short page is the real end. When ``cap`` full pages have been read the
    reader probes page ``cap + 1``: if rows remain, the list is incomplete and
    the caller must refuse instead of treating a prefix as the whole list. That
    direction is the fail-open one for GitHub, which returns comments, timeline
    events and reviews oldest-first: a cap drops the newest rows, exactly where
    a block or the newest verdict would be.
    """

    rows: list[dict[str, Any]] = []
    for page in range(1, cap + 1):
        chunk = api(f"{path}?per_page=100&page={page}")
        if not isinstance(chunk, list) or not chunk:
            return rows
        rows.extend(chunk)
        if len(chunk) < 100:
            return rows
    extra = api(f"{path}?per_page=100&page={cap + 1}")
    if isinstance(extra, list) and extra:
        raise PaginationCapError(
            "pagination cap exceeded; the complete list was not read "
            f"({path}: page {cap + 1} still has {len(extra)} row(s) beyond "
            f"the {cap}-page cap)"
        )
    return rows


strip_noise = seat_token.strip_noise


def _verdict_context(stripped: str, match: re.Match[str]) -> tuple[str, str]:
    line_end = stripped.find("\n", match.end())
    if line_end == -1:
        line_end = len(stripped)
    line_start = stripped.rfind("\n", 0, match.end()) + 1
    return stripped[line_start:line_end], stripped[match.end() : line_end]


def bound_verdict(body: str, head: str) -> Optional[str]:
    """The verdict whose adjacent token is the full head SHA, or ``None``.

    Only the token next to the verdict phrase binds. A short prefix, an older
    full SHA, a SHA on a following line, or a full SHA elsewhere on the line all
    yield ``None`` — there is no fallback path.
    """

    stripped = strip_noise(body)
    match = VERDICT_RE.search(stripped)
    if not match:
        return None
    verdict = match.group(1).upper()
    _line, after = _verdict_context(stripped, match)
    sha_match = SHA_AFTER_VERDICT_RE.match(after)
    if not sha_match:
        return None
    sha = sha_match.group(1)
    if len(sha) != HEAD_LEN or sha.lower() != head.lower():
        return None
    return verdict


def _issue_comments(pr_number: str) -> list[dict[str, Any]]:
    """Every issue comment, following pagination up to ten pages.

    The claim comment is not guaranteed to be on page one, and a claim the gate
    cannot see reads as "no seat", which would refuse a legitimate PASS. The cap
    is probed with one more page: a full tenth page with rows after it raises
    ``PaginationCapError`` so a newest verdict past the cap is refused rather
    than shadowed by an older visible one.
    """

    return _pages(_api, f"/issues/{pr_number}/comments", cap=10)


def _newest(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest first, using whichever timestamp the object carries.

    Reviews carry ``submitted_at``; issue comments carry ``created_at``. Keying
    only on ``submitted_at`` left every comment at ``""``, so the sort was a
    stable no-op and the API's oldest-first order survived — which made an older
    PASS comment shadow a newer REQUEST_CHANGES at the same head.
    """

    return sorted(
        items,
        key=lambda item: str(item.get("submitted_at") or item.get("created_at") or ""),
        reverse=True,
    )


LIVE_VERDICT_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED"})


def live_verdict_failure(
    reviews: list[dict[str, Any]],
    reviewer: str,
    head: str,
    required: int,
) -> Optional[str]:
    """The refusal for more live verdicts at *head* than the tier requires.

    `#565`: `#507` carried two live APPROVED reviews at one head and the checker
    read only the newest, so a duplicate PASS was invisible. A live verdict is a
    submitted APPROVED/CHANGES_REQUESTED review by the reviewer account whose
    `commit_id` is the head; a DISMISSED review is not live, which is exactly the
    mechanical evidence that the older one was superseded (the dismissal message
    is not exposed on the review object, so the state is the strongest check the
    API offers). A T3 head legitimately carries two verdicts, one per seat: the
    limit is the tier's seat count, floored at one. The message names every live
    review id so the operator can dismiss the older one by name.
    """

    live: list[dict[str, Any]] = []
    for review in reviews:
        login = ((review.get("user") or {}).get("login") or "").strip()
        if login != reviewer:
            continue
        if review.get("state") not in LIVE_VERDICT_STATES:
            continue
        if not review.get("submitted_at"):
            continue  # a draft is not a verdict (#554)
        commit = str(review.get("commit_id") or head).lower()
        if commit != head.lower():
            continue
        live.append(review)
    limit = max(int(required or 0), 1)
    if len(live) <= limit:
        return None
    rows = ", ".join(
        f"review {review.get('id')} {review.get('state')}" for review in live
    )
    return (
        f"head {head[:7]} carries {len(live)} live verdicts by {reviewer} "
        f"({rows}), more than the {limit} its tier requires; dismiss every older "
        f"one with `Superseded by review <id> on {head[:12]}` and keep one "
        "verdict per seat"
    )


def _ref_failure(head: str, failures: list[str], notes: list[str]) -> str:
    lines = [
        f"verdict PASS at {head} cites a line that does not exist at that sha",
        *failures,
        *notes,
    ]
    return "\n".join(lines)


def evaluate() -> tuple[bool, str]:
    # No security decision is made here. The one veto lives in `merge_gate.py`
    # (#193: structured block/clear statements, `SECURITY_LOGINS` clearance
    # authority, every comment page read). A second prose-based veto here
    # disagreed with it in both directions and was removed.
    pr_number = os.environ["PR"]
    reviewer = os.environ.get("REVIEWER_LOGIN", "HugoXK-bot")
    pull = _api(f"/pulls/{pr_number}")
    author = pull["user"]["login"]
    head = pull["head"]["sha"]
    # The tier decides how many seats a PASS needs (#556). The table lives in
    # `seat_token` so this gate and `scripts/check-verdict.py` cannot disagree;
    # only a declared `risk:T3` raises the count, because the path floor tops out
    # at T2 and T2 asks for one seat.
    labels = [
        str((row or {}).get("name") or "") for row in (pull.get("labels") or [])
    ]
    required = seat_token.seats_required(labels)
    tier = seat_token.declared_tier(labels) or "no risk label"
    verified_seats: dict[str, str] = {}

    if author == reviewer:
        return False, f"reviewer {reviewer} is the PR author; identities must be separate"

    try:
        comments = _issue_comments(pr_number)
        reviews = _pages(_api, f"/pulls/{pr_number}/reviews", cap=20)
    except PaginationCapError as exc:
        return False, str(exc)
    # Pass the API rows through: `seat_token` owns the author rule, and it needs
    # the comment id to name an ignored claim by author instead of dropping it
    # silently (#559 item 4).
    claim_comments = comments
    # A dismissed review is not a verdict (#875). Its body still carries the
    # verdict and token it was submitted with, so feeding it to `seat_token.verify`
    # turned a dismissed ghost's stale token into the gate's failure and shadowed
    # the real one (janus#852: one T3 seat present, token digest reported).
    # Only `live_verdict_failure` keeps reading the full list: it already ignores
    # DISMISSED by state and must keep counting what is live (#565).
    mine = [
        row
        for row in reviews
        if row["user"]["login"] == reviewer and row.get("state") != "DISMISSED"
    ]
    # A draft is not a verdict (#554). A PENDING review carries
    # `submitted_at: null` but a real `created_at`, so `_newest` — which sorts on
    # either field — would sort the draft ahead of an already submitted PASS and
    # the gate would refuse it for a field it can never have, shadowing the
    # verdict that is actually there. Order only what was submitted; a submitted
    # review that somehow lacks the field is still refused by `_ordering_failure`.
    drafts = [row for row in mine if not row.get("submitted_at")]
    for review in _newest([row for row in mine if row.get("submitted_at")]):
        verdict = bound_verdict(review.get("body") or "", head)
        if verdict == "PASS":
            bad, notes = check_refs(review.get("body") or "", head)
            if bad:
                return False, _ref_failure(head, bad, notes)
            seat, seat_detail = seat_token.verify(
                claim_comments,
                review.get("body") or "",
                head,
                verdict_at=review.get("submitted_at"),
            )
            if seat is None:
                return False, seat_detail
            verified_seats.setdefault(seat, seat_detail)
            if len(verified_seats) >= required:
                # #565: two live verdicts by the same seat are only refused once
                # the newest one is a *valid* PASS. Refusing here rather than on
                # the raw count keeps a named refusal ("not a reviewer seat",
                # "claim is stale") in front of the generic duplicate message.
                duplicate = live_verdict_failure(reviews, reviewer, head, required)
                if duplicate is not None:
                    return False, duplicate
                return True, (
                    f"{reviewer} verdict PASS at {head[:7]} (review; {seat_detail})"
                )
        if verdict == "REQUEST_CHANGES":
            return False, f"{reviewer} verdict REQUEST_CHANGES at {head[:7]}"

    duplicate = live_verdict_failure(reviews, reviewer, head, required)
    if duplicate is not None:
        return False, duplicate

    for comment in _newest(
        [row for row in comments if row["user"]["login"] == reviewer]
    ):
        verdict = bound_verdict(comment.get("body") or "", head)
        if verdict == "PASS":
            bad, notes = check_refs(comment.get("body") or "", head)
            if bad:
                return False, _ref_failure(head, bad, notes)
            seat, seat_detail = seat_token.verify(
                claim_comments,
                comment.get("body") or "",
                head,
                verdict_at=comment.get("created_at"),
            )
            if seat is None:
                return False, seat_detail
            verified_seats.setdefault(seat, seat_detail)
            if len(verified_seats) >= required:
                # #565: two live verdicts by the same seat are only refused once
                # the newest one is a *valid* PASS. Refusing here rather than on
                # the raw count keeps a named refusal ("not a reviewer seat",
                # "claim is stale") in front of the generic duplicate message.
                duplicate = live_verdict_failure(reviews, reviewer, head, required)
                if duplicate is not None:
                    return False, duplicate
                return True, (
                    f"{reviewer} verdict PASS at {head[:7]} (comment; {seat_detail})"
                )
        if verdict == "REQUEST_CHANGES":
            return False, f"{reviewer} verdict REQUEST_CHANGES at {head[:7]}"

    if verified_seats:
        found = ", ".join(sorted(s for s in verified_seats))
        return False, (
            f"seat: {tier} needs {required} seats at {head}; found {found} — "
            "a second seat must claim and post its own PASS at this head "
            "(one PASS per seat, each bound to its own token)"
        )

    waiting = (
        f"waiting for 'Verdict: PASS at {head}' from {reviewer} "
        "(the adjacent token must be the full head SHA)"
    )
    if drafts:
        ids = ", ".join(f"#{row.get('id')}" for row in drafts)
        waiting += (
            f"; {len(drafts)} review(s) from {reviewer} are still drafts ({ids})"
            " with `submitted_at: null`, and a draft is not a verdict — submit it"
            " so it counts"
        )
    return False, waiting


def main() -> None:
    ok, detail = evaluate()
    print(detail)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
