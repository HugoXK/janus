"""Require a reviewer approval (or a PASS comment) on a pull request.

The reviewer identity is separate from the developer identity:
  developer: HugoXK <ke.xu@zju.edu.cn>
  reviewer:  HugoXK-bot (hugo2001xk@gmail.com)

The script is read-only. It uses the GitHub API and never runs pull request code.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

# A PASS line may bind to the head by full SHA or a prefix long enough that
# grinding a new commit onto it is infeasible (12 hex characters = 2**48).
MIN_PASS_SHA = 12
_PASS_BINDING = re.compile(r"\bPASS\b[^\n]*?\b([0-9a-fA-F]{12,40})\b")
_SECURITY_CLEARED = re.compile(r"security[\s-]*block[^.]*?\bcleared\b", re.IGNORECASE)
_SECURITY_MENTION = re.compile(r"security[\s-]*block", re.IGNORECASE)


def _api(path: str) -> dict:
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


def evaluate() -> tuple[bool, str]:
    pr_number = os.environ["PR"]
    reviewer = os.environ.get("REVIEWER_LOGIN", "HugoXK-bot")
    pull = _api(f"/pulls/{pr_number}")
    author = pull["user"]["login"]
    head = pull["head"]["sha"]

    if author == reviewer:
        return False, f"reviewer {reviewer} is the PR author; identities must be separate"

    reviews = _api(f"/pulls/{pr_number}/reviews?per_page=100")
    latest: dict[str, dict] = {}
    for review in sorted(reviews, key=lambda item: str(item.get("submitted_at") or "")):
        latest[review["user"]["login"]] = review
    approval = latest.get(reviewer)
    if (
        approval
        and approval.get("state") == "APPROVED"
        and approval.get("commit_id") == head
    ):
        return True, f"{reviewer} approved {head[:7]}"

    comments = _api(f"/issues/{pr_number}/comments?per_page=100")

    # A live security veto outranks any approval: the machine veto must never
    # degrade to advisory. Only a comment that says the block is cleared lifts
    # it, and the PR author's own comments cannot lift it.
    veto: str | None = None
    for comment in comments:
        if comment["user"]["login"] == author:
            continue
        body = comment.get("body") or ""
        if not _SECURITY_MENTION.search(body):
            continue
        veto = (
            None
            if _SECURITY_CLEARED.search(body)
            else f"{comment['user']['login']}: {body.strip()[:160]}"
        )
    if veto is not None:
        return False, f"open security-block on {head[:7]} — {veto}"

    # Verdict comments supersede each other in order: a later REQUEST_CHANGES
    # at the same head voids an earlier PASS even when no commit moved.
    verdict = "none"
    bound = ""
    for comment in comments:
        if comment["user"]["login"] != reviewer:
            continue
        body = comment.get("body") or ""
        if "REQUEST_CHANGES" in body.upper():
            verdict = "changes"
            bound = ""
            continue
        for match in _PASS_BINDING.finditer(body):
            token = match.group(1).lower()
            if head.lower().startswith(token):
                verdict = "pass"
                bound = token
                break
    if verdict == "pass":
        return True, f"{reviewer} left a PASS comment bound to {bound}"

    return (
        False,
        f"waiting for an APPROVED review on {head[:7]} or a 'PASS <sha>' comment "
        f"from {reviewer} naming at least {MIN_PASS_SHA} characters of {head[:7]}",
    )


def main() -> None:
    ok, detail = evaluate()
    print(detail)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
