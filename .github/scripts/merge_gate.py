"""Require reviewer approval and a green tests-ok check before merge.

A live `security-block` outranks both: the machine veto must never degrade to
advice. The veto is visible in two forms — the `security-block` label, and a
`security-block` comment from a seat other than the PR author — and it is lifted
only by a `security-clear` comment from the security seat (or the owner) written
**after** the block. The PR author's own comments can never lift it.

This is defence in depth, not the operative enforcement point: a comment or a
label change fires no `pull_request` event, so no run lands on the head and the
required contexts keep their previous conclusions. The gate that actually stops
a merge is `check-verdict.sh` at merge time; it reads the same two sources.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any, Optional

from review_gate import _api, evaluate

SECURITY_LOGIN = os.environ.get("SECURITY_LOGIN", "HugoXK")
BLOCK_LABEL = "security-block"
CLEAR_MARKER = "security-clear"
BLOCK_MARKER = "security-block"

# A comment that *discusses* a marker in backticks is not making the claim.
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
# A mention of clearance that is denied ("security-clear is not valid", "no
# security-clear posted") must not be read as clearing anything. #191's
# clearance regex was negation-blind, so those sentences lifted its veto. The
# negation has to sit near the marker: "security-clear: reviewed, no finding"
# is an ordinary clearance and must still lift.
NEGATED_BEFORE_RE = re.compile(
    r"\b(?:not|no|never|cannot|can't|won't|without|invalid|denied|refus\w*|"
    r"pending|await\w*)\b[^.;!?\n]{0,40}?security-clear"
)
NEGATED_AFTER_RE = re.compile(
    r"security-clear\b[^.;!?\n]{0,40}?\b(?:not|never|isn't|wasn't|doesn't|"
    r"won't|invalid|denied|pending|await\w*)\b"
)


def _visible(body: str) -> str:
    """Body with inline-code spans blanked, lower-cased."""

    return INLINE_CODE_RE.sub(" ", body or "").lower()


def _claims_clear(visible: str) -> bool:
    """True when the text asserts a clearance rather than denying one."""

    if CLEAR_MARKER not in visible:
        return False
    if NEGATED_BEFORE_RE.search(visible) or NEGATED_AFTER_RE.search(visible):
        return False
    return True


def _timeline(pr_number: str) -> list[dict[str, Any]]:
    """Every timeline event, following pagination.

    The `labeled` event that carries a veto's timestamp is not necessarily on the
    first page: on a busy PR it can be hundreds of events back. Reading only page
    one would make a present label look timestamp-less, so paginate until a short
    page (capped, to bound a required check's API traffic).
    """

    rows: list[dict[str, Any]] = []
    for page in range(1, 21):
        chunk = _api(f"/issues/{pr_number}/timeline?per_page=100&page={page}")
        if not isinstance(chunk, list) or not chunk:
            break
        rows.extend(chunk)
        if len(chunk) < 100:
            break
    return rows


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

    Fail-closed also governs missing data: a `security-block` label whose
    `labeled` event cannot be located still blocks. Clearance is only ever the
    `clears` list — a blocking comment is never cancelled by another comment
    that happens to mention `security-clear` — and a mention that denies
    clearance ("not cleared", "no security-clear") does not join that list.
    """

    pull = _api(f"/pulls/{pr_number}")
    labels = {label.get("name") for label in pull.get("labels") or []}
    label_at = _labelled_block_at(pr_number) if BLOCK_LABEL in labels else None

    clears = [
        _stamp(comment)
        for comment in _comments(pr_number)
        if comment.get("user", {}).get("login") in {SECURITY_LOGIN, "HugoXK"}
        and comment.get("user", {}).get("login") != author
        and _claims_clear(_visible(comment.get("body") or ""))
    ]

    def cleared_after(stamp: Optional[str]) -> bool:
        if not clears:
            return False
        if stamp is None:
            return True
        return max(clears) > stamp

    if BLOCK_LABEL in labels and label_at is None:
        return (
            f"{BLOCK_LABEL} label is set but its `labeled` timeline event could "
            "not be located; failing closed"
        )

    if label_at is not None and not cleared_after(label_at):
        return f"{BLOCK_LABEL} label is set and no {CLEAR_MARKER} comment follows it"

    blocking: Optional[tuple[str, str]] = None
    for comment in _comments(pr_number):
        login = comment.get("user", {}).get("login")
        if login == author:
            continue
        visible = _visible(comment.get("body") or "")
        if BLOCK_MARKER not in visible:
            continue
        stamp = _stamp(comment)
        # A blocking comment is never cancelled here: clearance is only ever the
        # `clears` list above (security seat or owner, not the author, asserting
        # rather than denying). Letting a comment that mentions both markers
        # reset `blocking` is what let any third party self-lift at 3e030459.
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
