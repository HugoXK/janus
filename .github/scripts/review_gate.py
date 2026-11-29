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
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
SECURITY_MENTION_RE = re.compile(r"security[\s-]*block", re.IGNORECASE)
SECURITY_CLEARED_RE = re.compile(
    r"security[\s-]*block[^.\n]*?\b(cleared|lifted|withdrawn|resolved)\b",
    re.IGNORECASE,
)
SECURITY_CLEARED_NEGATED_RE = re.compile(
    r"\b(?:not|never|cannot|can't|isn't|wasn't|won't)\b[^.\n]{0,16}"
    r"\b(?:be\s+)?(?:cleared|lifted|withdrawn|resolved)\b",
    re.IGNORECASE,
)
SECURITY_CLEARED_PENDING_RE = re.compile(
    r"\buntil\b[^.\n]{0,60}\b(?:cleared|lifted|withdrawn|resolved)\b",
    re.IGNORECASE,
)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
HEAD_LEN = 40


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


def strip_noise(body: str) -> str:
    """Drop fenced code blocks and `>`-quoted lines before parsing verdicts."""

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


def _lifts_veto(body: str) -> bool:
    """Whether a comment says the block is cleared, negation-aware.

    ``cleared`` alone is not enough: "security-block is not cleared",
    "security-block stands; it is not cleared", and "security-block cannot be
    cleared until ..." all contain the word while asserting the opposite, and a
    veto lifted by the sentence that says it is still open is worse than none.
    """

    if not SECURITY_CLEARED_RE.search(body):
        return False
    if SECURITY_CLEARED_NEGATED_RE.search(body):
        return False
    if SECURITY_CLEARED_PENDING_RE.search(body):
        return False
    return True


def security_veto(comments: list[dict[str, Any]], *, author: str) -> Optional[str]:
    """The open ``security-block`` comment, if a live one stands.

    The veto is machine-level: it outranks a bound verdict, so an approval can
    never outvote Security. Only the newest non-author comment that mentions a
    ``security-block`` decides, and it lifts the veto only when it says the
    block is cleared. The PR author cannot lift their own veto.
    """

    veto: Optional[str] = None
    for comment in reversed(_newest(comments)):
        if comment.get("user", {}).get("login") == author:
            continue
        # Strip fenced/quoted text and inline code: a comment that *discusses*
        # a `security-block` in prose or code is not a veto. A real veto states
        # it plainly, the way Security writes it.
        body = INLINE_CODE_RE.sub("", strip_noise(comment.get("body") or ""))
        if not SECURITY_MENTION_RE.search(body):
            continue
        if _lifts_veto(body):
            veto = None
        else:
            login = comment.get("user", {}).get("login") or "unknown"
            veto = f"{login}: {body.strip()[:160]}"
    return veto


def evaluate() -> tuple[bool, str]:
    pr_number = os.environ["PR"]
    reviewer = os.environ.get("REVIEWER_LOGIN", "HugoXK-bot")
    pull = _api(f"/pulls/{pr_number}")
    author = pull["user"]["login"]
    head = pull["head"]["sha"]

    if author == reviewer:
        return False, f"reviewer {reviewer} is the PR author; identities must be separate"

    comments = _api(f"/issues/{pr_number}/comments?per_page=100")
    veto = security_veto(comments, author=author)
    if veto is not None:
        return False, f"open security-block on {head[:7]} — {veto}"

    reviews = _api(f"/pulls/{pr_number}/reviews?per_page=100")
    for review in _newest([row for row in reviews if row["user"]["login"] == reviewer]):
        verdict = bound_verdict(review.get("body") or "", head)
        if verdict == "PASS":
            return True, f"{reviewer} verdict PASS at {head[:7]} (review)"
        if verdict == "REQUEST_CHANGES":
            return False, f"{reviewer} verdict REQUEST_CHANGES at {head[:7]}"

    for comment in _newest(
        [row for row in comments if row["user"]["login"] == reviewer]
    ):
        verdict = bound_verdict(comment.get("body") or "", head)
        if verdict == "PASS":
            return True, f"{reviewer} verdict PASS at {head[:7]} (comment)"
        if verdict == "REQUEST_CHANGES":
            return False, f"{reviewer} verdict REQUEST_CHANGES at {head[:7]}"

    return (
        False,
        f"waiting for 'Verdict: PASS at {head}' from {reviewer} "
        "(the adjacent token must be the full head SHA)",
    )


def main() -> None:
    ok, detail = evaluate()
    print(detail)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
