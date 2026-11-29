"""Require reviewer approval and a green tests-ok check before merge.

A live `security-block` outranks both: the machine veto must never degrade to
advice. The veto is visible in two forms — the `security-block` label, and a
blocking comment — and it is lifted only by a clearance written **after** the
block. Both vocabularies count: the `security-block`/`security-clear` markers
and the sentences the seats actually write (`Security: BLOCK at …`,
`Security: no blocker at …`).

Provenance decides who may lift: a clear from any login but the PR author's
lifts any block, while the author's login lifts only a block that same login
posted or one derived from the label. Under a single shared account that is the
only separable axis, and it is what lets the real #47 lift work without letting
an author launder another seat's block.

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

# The sentences the seats actually write. #47's block is
# "Security: BLOCK at `ddafc8bb0e11…`" and its lift is
# "Security: no blocker at `04674d6d…`" — neither contains either marker, so a
# marker-only parser is blind to the only real veto and its only real clear.
BLOCK_CLAIM_RE = re.compile(r"security-?block\b|security:\s*block\b")
CLEAR_CLAIM_RE = re.compile(
    r"security-clear\b|security:\s*(?:no\s+blocker|clear|cleared)\b"
)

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


def _claims_block(visible: str) -> bool:
    return BLOCK_CLAIM_RE.search(visible) is not None


def _claims_clear(visible: str) -> bool:
    """True when the text asserts a clearance rather than denying one.

    A comment that also claims a block is quoting one, not lifting it, so it is
    ambiguous and does not count as clearance.
    """

    if CLEAR_CLAIM_RE.search(visible) is None:
        return False
    if _claims_block(visible):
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

    Provenance decides who may lift. A clear from a login other than the PR
    author's lifts any block; the author's login lifts only a block that same
    login posted, or a label-derived one. With every role on one account this is
    the only separable axis: refusing the author outright deadlocks the one
    legitimate lift we have, and accepting it unconditionally launders another
    seat's block.

    Fail-closed governs missing and ambiguous data: a `security-block` label
    whose `labeled` event cannot be located still blocks; a comment naming both
    a block and a clearance is quoting one, not lifting it, so it is not
    clearance; and a mention that denies clearance ("not cleared", "no
    security-clear") does not join the list either.
    """

    pull = _api(f"/pulls/{pr_number}")
    labels = {label.get("name") for label in pull.get("labels") or []}
    label_at = _labelled_block_at(pr_number) if BLOCK_LABEL in labels else None

    clears = [
        (_stamp(comment), comment.get("user", {}).get("login"))
        for comment in _comments(pr_number)
        if _claims_clear(_visible(comment.get("body") or ""))
    ]

    def cleared_after(stamp: Optional[str], block_login: Optional[str] = None) -> bool:
        """A non-author clear lifts anything; the author retracts only its own.

        With one shared login, "the author may not clear" would deadlock the
        only legitimate lift we have (the security seat *is* the author's
        login), while "the author may clear" would launder another seat's
        block. So provenance decides: a clear from any login but the author's
        lifts any block, the author's login lifts its own block or a
        label-derived one, and never a block posted by another login.
        """

        def eligible(login: Optional[str]) -> bool:
            if login != author:
                return True
            return block_login is None or login == block_login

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
    for comment in _comments(pr_number):
        login = comment.get("user", {}).get("login")
        visible = _visible(comment.get("body") or "")
        if not _claims_block(visible):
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
