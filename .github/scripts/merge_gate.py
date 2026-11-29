"""Require reviewer approval and a green tests-ok check before merge.

A live `security-block` outranks both: the machine veto must never degrade to
advice. The veto is visible in two forms — the `security-block` label, and a
`security-block` comment from a seat other than the PR author — and it is lifted
only by a `security-clear` comment from the security seat (or the owner) written
**after** the block. The PR author's own comments can never lift it.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Optional

from review_gate import _api, evaluate

SECURITY_LOGIN = os.environ.get("SECURITY_LOGIN", "HugoXK")
BLOCK_LABEL = "security-block"
CLEAR_MARKER = "security-clear"
BLOCK_MARKER = "security-block"


def _timeline(pr_number: str) -> list[dict[str, Any]]:
    rows = _api(f"/issues/{pr_number}/timeline?per_page=100")
    return rows if isinstance(rows, list) else []


def _comments(pr_number: str) -> list[dict[str, Any]]:
    rows = _api(f"/issues/{pr_number}/comments?per_page=100")
    return rows if isinstance(rows, list) else []


def _stamp(row: dict[str, Any]) -> str:
    return str(row.get("created_at") or row.get("submitted_at") or "")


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
    """Return a reason string when a live security block stands, else ``None``.

    Two independent sources feed it: the label (with its own timestamp) and
    comments from anyone but the author. The newest blocking signal decides; a
    `security-clear` from the security seat or the owner only counts when it was
    written after that signal.

    The author is excluded from clears as well as from blocks. While every role
    shares one account, an author-posted clear is indistinguishable from a
    self-clear, so the card's decision is fail-closed: provenance that cannot be
    told apart is not accepted, and only a distinct security identity (or a human
    removing the label) lifts a block.
    """

    pull = _api(f"/pulls/{pr_number}")
    labels = {label.get("name") for label in pull.get("labels") or []}
    label_at = _labelled_block_at(pr_number) if BLOCK_LABEL in labels else None

    clears = [
        _stamp(comment)
        for comment in _comments(pr_number)
        if comment.get("user", {}).get("login") in {SECURITY_LOGIN, "HugoXK"}
        and comment.get("user", {}).get("login") != author
        and CLEAR_MARKER in (comment.get("body") or "").lower()
    ]

    def cleared_after(stamp: Optional[str]) -> bool:
        if not clears:
            return False
        if stamp is None:
            return True
        return max(clears) > stamp

    if label_at is not None and not cleared_after(label_at):
        return f"{BLOCK_LABEL} label is set and no {CLEAR_MARKER} comment follows it"

    blocking: Optional[tuple[str, str]] = None
    for comment in _comments(pr_number):
        if comment.get("user", {}).get("login") == author:
            continue
        body = (comment.get("body") or "").lower()
        if BLOCK_MARKER not in body:
            continue
        stamp = _stamp(comment)
        if CLEAR_MARKER in body:
            blocking = None
            continue
        if blocking is None or stamp >= blocking[0]:
            blocking = (stamp, (comment.get("body") or "").strip()[:160])

    if blocking is not None and not cleared_after(blocking[0]):
        return f"security veto stands: {blocking[1]}"

    return None


def _tests_ok(head: str) -> bool:
    checks = _api(f"/commits/{head}/check-runs?per_page=100")
    runs = [
        run for run in checks.get("check_runs", []) if run.get("name") == "tests-ok"
    ]
    latest = max(
        runs,
        key=lambda run: str(run.get("completed_at") or run.get("started_at") or ""),
        default=None,
    )
    return bool(
        latest is not None
        and latest.get("status") == "completed"
        and latest.get("conclusion") == "success"
    )


def main() -> None:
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

    if not _tests_ok(head):
        print(f"tests-ok is not green on {head[:7]}")
        sys.exit(1)

    print(f"merge gate: PASS on {head[:7]}")


if __name__ == "__main__":
    main()
