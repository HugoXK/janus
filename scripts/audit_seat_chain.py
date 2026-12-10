"""#559: print the seat chain a merged PR rests on, and name what is broken.

Read-only; the record writer stays in `scripts/merge-pr.sh` and the duplicate-PASS
rule stays in `review_gate.live_verdict_failure()`, which this script calls. Exit
1 when any finding is printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = ROOT / ".github" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import review_gate  # noqa: E402  (after the sys.path bootstrap)
import seat_token  # noqa: E402

PREFIX = "<!-- merge-record: {}#{}@"
MARKER_RE = re.compile(r"merge-record: \S+#\d+@(?P<sha>[0-9a-f]{40})")
GATED_RE = re.compile(r"^gated head:\s*(?P<sha>[0-9a-f]{40})\s*$", re.MULTILINE)
ROWS = (
    (GATED_RE, "`gated head:`"),
    (re.compile(r"^security row:\s*\S", re.MULTILINE), "`security row:`"),
    (re.compile(r"^gate script \S+ blob \S+ sha256 [0-9a-f]{64}$", re.MULTILINE), "`gate script ...`"),
)


def _get(path: str) -> Any:
    """One authenticated GET against `GH_REPO`."""

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GH_TOKEN is required")
    request = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GH_REPO']}{path}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "janus-audit-seat-chain"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # fixed https URL, no user-controlled input
        return json.loads(response.read().decode())


def audit_record(
    repo: str, pr: int, merge_sha: str, comments: list[dict[str, Any]]
) -> tuple[Optional[int], Optional[str], list[str]]:
    """(record comment id, gated head, findings) for one merge record."""

    rows = [r for r in comments if PREFIX.format(repo, pr) in str(r.get("body") or "")]
    if not rows:
        return None, None, [f"pr #{pr}: merged at {merge_sha} has no merge-record marker"]
    findings = []
    if len(rows) > 1:
        ids = ", ".join(str(row.get("id")) for row in rows)
        findings.append(f"pr #{pr}: {len(rows)} merge records ({ids}); one merge has one record")
    body = str(rows[0].get("body") or "")
    marker = MARKER_RE.search(body)
    if marker is None or marker.group("sha") != merge_sha:
        named = marker.group("sha") if marker else "(none)"
        findings.append(
            f"pr #{pr}: the record names merge commit {named} but GitHub merged {merge_sha}"
        )
    for pattern, label in ROWS:
        if pattern.search(body) is None:
            findings.append(f"pr #{pr}: the record carries no {label} line")
    gated = GATED_RE.search(body)
    record_id = rows[0].get("id")
    return (
        int(record_id) if record_id is not None else None,
        gated.group("sha") if gated else None,
        findings,
    )


def audit_claims(
    pr: int, head: Optional[str], comments: list[dict[str, Any]]
) -> tuple[list[tuple], list[str]]:
    """(claim rows ``(id, seat, author, created)``, findings) for the PR."""

    rows: list[tuple] = []
    findings: list[str] = []
    for comment in comments:
        login = str(((comment.get("user") or {}).get("login")) or "")
        created = str(comment.get("created_at") or "")
        updated = str(comment.get("updated_at") or "")
        claim, refusal = seat_token.parse_claim(
            str(comment.get("body") or ""), author=login or None, created_at=created or None
        )
        if claim is None:
            if refusal:
                findings.append(f"pr #{pr}: {refusal}")
            continue
        if head is not None and claim.head != head.lower():
            findings.append(
                f"pr #{pr}: claim {comment.get('id')} from {login} binds {claim.head[:12]}, "
                f"not the gated head {head[:12]}"
            )
        if updated and created and updated != created:
            findings.append(
                f"pr #{pr}: claim {comment.get('id')} by {login} for {claim.seat} was edited "
                f"after it was posted (created {created}, last edited {updated})"
            )
        rows.append((comment.get("id"), claim.seat, login, created))
    return rows, findings


def audit_verdicts(
    pr: int, head: str, reviews: list[dict[str, Any]], labels: list[str]
) -> tuple[list[str], list[str]]:
    """(live verdict rows ``id@STATE``, findings) — duplicate PASS included."""

    login = os.environ.get("REVIEWER_LOGIN", "HugoXK-bot")
    refusal = review_gate.live_verdict_failure(
        reviews, login, head, seat_token.seats_required(labels)
    )
    live = [
        f"{review.get('id')}@{review.get('state')}"
        for review in reviews
        if str(((review.get("user") or {}).get("login")) or "") == login
        and review.get("state") in review_gate.LIVE_VERDICT_STATES
        and review.get("submitted_at")
        and str(review.get("commit_id") or head).lower() == head.lower()
    ]
    return live, ([f"pr #{pr}: {refusal}"] if refusal else [])


def main(argv: Optional[list[str]] = None) -> int:
    """Read one PR's chain, print it, and name every gap."""

    parser = argparse.ArgumentParser(description="#559: audit the seat chain of merged PRs")
    parser.add_argument("prs", nargs="+", type=int)
    args = parser.parse_args(argv)
    findings: list[str] = []
    for pr in args.prs:
        try:
            view = _get(f"/pulls/{pr}")
            merge_sha = str(view.get("merge_commit_sha") or "")
            if not merge_sha or not view.get("merged_at"):
                raise RuntimeError("not merged, so there is no merge record to audit")
            comments = _get(f"/issues/{pr}/comments?per_page=100")
            record_id, head, record_findings = audit_record(
                os.environ["GH_REPO"], pr, merge_sha, comments
            )
            head = head or str((view.get("head") or {}).get("sha") or "")
            claims, claim_findings = audit_claims(pr, head, comments)
            labels = [str((row or {}).get("name") or "") for row in view.get("labels") or []]
            verdicts, verdict_findings = audit_verdicts(
                pr, head, _get(f"/pulls/{pr}/reviews?per_page=100"), labels
            )
            seats = " ".join(f"{cid}:{seat}:{author}:{created}" for cid, seat, author, created in claims)
            print(
                f"chain: pr #{pr} head {head[:12]} merge {merge_sha[:12]} record {record_id or '-'} "
                f"claims {seats or '-'} verdicts {','.join(verdicts) or '-'}"
            )
            findings += record_findings + claim_findings + verdict_findings
        except RuntimeError as exc:
            findings.append(f"pr #{pr}: {exc}")
    for finding in findings:
        print(f"finding: {finding}")
    print(f"audit: {len(args.prs)} chain(s) checked, {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
