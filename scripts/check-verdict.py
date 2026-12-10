#!/usr/bin/env python3
"""Check that a PASS verdict binds the current PR head (#413).

The repo-local half of the merge gate: run it by hand — or from the merge
wiring that lands separately — before ``gh pr merge``, so a verdict that is
missing, short, stale or written by the wrong seat refuses the merge here
instead of relying on the operator's memory. It prints one
``DO NOT MERGE: <reason>`` line per failure.

It owns verdict binding (the newest review by the reviewer account, its
``Verdict: PASS at <40-hex>``, the 800-character floor, and a ``Seat-token``
that resolves through ``seat_token.verify()`` to the claim posted for this
head) and the tier's seat count (``risk:T3`` two claimed seats, ``risk:T1`` and
``risk:T2`` one). It does not re-implement the checks-green rollup or the
security row: the row is delegated to
``.github/scripts/merge_gate.py --veto-only --require-security-row``, and the
``Verdict:``/claim parsers live in ``review_gate.py``/``seat_token.py``, so
there is one source of truth per gate.

Usage::

    scripts/check-verdict.py <owner/repo> <pr> [--head <sha>] [--merge-gate PATH]

Exit 0 on ``MERGE OK`` and 1 on any refusal.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS = ROOT / ".github" / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import merge_gate  # noqa: E402  (after the sys.path bootstrap)
import review_gate  # noqa: E402  (after the sys.path bootstrap)
import seat_token  # noqa: E402

#: The verdict is posted by the review account, never by the author.
REVIEWER_ENV = "MERGE_VERDICT_REVIEWER"
DEFAULT_REVIEWER = "HugoXK-bot"

#: Declared seats per tier, from ``docs/REVIEW-CHECKLIST.md``: a ``risk:T3`` PR
#: needs two distinct claimed seats, a ``risk:T1``/``risk:T2`` PR one. The table
#: and its lookup live in ``seat_token`` (#556) so the merge script and the
#: branch-protected gate cannot drift; these names stay as the local contract.
SEATS_BY_TIER = seat_token.SEATS_BY_TIER

MIN_VERDICT_CHARS = 800
DEFAULT_MERGE_GATE = _SCRIPTS / "merge_gate.py"


def reviewer_login() -> str:
    """The reviewer account; overridable for a deployment with another seat."""

    return (os.environ.get(REVIEWER_ENV) or DEFAULT_REVIEWER).strip()


def declared_tier(labels: list[str]) -> Optional[str]:
    """The highest ``risk:`` tier declared on the PR, or ``None``."""

    return seat_token.declared_tier(labels)


def seats_required(labels: list[str]) -> int:
    """How many claimed seats the declared tier needs."""

    return seat_token.seats_required(labels)


def _login(row: dict[str, Any]) -> str:
    return ((row.get("user") or {}).get("login") or "").strip()


def claim_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The API rows, unchanged: ``seat_token`` owns the claim parser.

    The rows carry the author, the timestamp and the comment id. The timestamp
    lets ``seat_token.verify()`` refuse a claim posted after the verdict it
    authorizes (#545); the id lets it name an ignored claim's author instead of
    dropping it silently (#559 item 4). Re-projecting the rows here used to drop
    the id.
    """

    return comments


def seat_verdicts(
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    head: str,
) -> list[tuple[Optional[str], str]]:
    """``(seat, detail)`` for every APPROVED verdict naming *head*.

    A ``None`` seat is a PASS that ``seat_token.verify()`` refused, and ``detail``
    says why (no claim, another head, a mismatched token). Callers keep the
    detail so the refusal quotes it instead of a bare "found 0".
    """

    claims = claim_comments(comments)
    results: list[tuple[Optional[str], str]] = []
    for review in reviews:
        if review.get("state") != "APPROVED":
            continue
        body = review.get("body") or ""
        if review_gate.bound_verdict(body, head) != "PASS":
            continue
        results.append(
            seat_token.verify(
                claims, body, head, verdict_at=review.get("submitted_at")
            )
        )
    return results


def verdict_failures(
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    labels: list[str],
    head: str,
) -> list[str]:
    """Refusals owned by the verdict binding; empty means bound."""

    failures: list[str] = []
    reviewer = reviewer_login()
    mine = [review for review in reviews if _login(review) == reviewer]
    if not mine:
        failures.append(f"no review by {reviewer} on this PR")
        return failures

    newest = review_gate._newest(mine)[0]
    state = newest.get("state")
    if state != "APPROVED":
        failures.append(f"newest review by {reviewer} is {state!r}, not APPROVED")
        return failures

    body = newest.get("body") or ""
    if review_gate.bound_verdict(body, head) != "PASS":
        failures.append(
            f"newest review by {reviewer} has no 'Verdict: PASS at {head}' line "
            "(the adjacent token must be the full head sha)"
        )
    if len(body) < MIN_VERDICT_CHARS:
        failures.append(
            f"verdict too short ({len(body)} chars < {MIN_VERDICT_CHARS})"
        )

    # Every APPROVED verdict binds through seat_token.verify(), tier or not
    # (#709). The tier only decides how many distinct seats are required; an
    # untiered PR used to reach the count block with `required == 0` and skip
    # verification entirely, so a PASS line with no claim was mergeable.
    newest_seat, newest_detail = seat_token.verify(
        claim_comments(comments),
        body,
        head,
        verdict_at=newest.get("submitted_at"),
    )
    if newest_seat is None:
        failures.append(
            newest_detail
            or f"the verdict at {head[:12]} is not bound to a claimed seat"
        )

    required = seats_required(labels)
    if required:
        results = seat_verdicts(mine, comments, head)
        seats: list[str] = []
        details: list[str] = []
        for seat, detail in results:
            if seat is None:
                if detail:
                    details.append(detail)
                continue
            folded = seat.casefold()
            if folded not in seats:
                seats.append(folded)
        if len(seats) < required:
            shown = ", ".join(seats) or "none"
            message = (
                f"{declared_tier(labels)} needs {required} distinct claimed "
                f"seat(s) at {head[:12]} (found {len(seats)}: {shown})"
            )
            if details:
                # The card promises the refusal quotes the parser's reason: "no
                # claim", "another head" and "token mismatch" need different
                # fixes, and a bare count cannot tell them apart.
                message += "; " + "; ".join(details)
            failures.append(message)

    # #565: checked last so a named refusal above wins. Two live verdicts by the
    # same seat are still refused when the newest one is a valid PASS.
    duplicate = review_gate.live_verdict_failure(
        mine, reviewer, head, seats_required(labels)
    )
    if duplicate is not None and not failures:
        failures.append(duplicate)
    return failures


def security_row_failures(
    repo: str,
    pr: int,
    merge_gate: Path = DEFAULT_MERGE_GATE,
    *,
    token: Optional[str] = None,
) -> list[str]:
    """Delegate the security row to the gate script; refuse on its non-zero.

    The row is a release of a veto, so it is read by the same code that owns the
    veto: a second parser here could disagree with the required ``merge-gate``
    check. For ``risk:T2``/``risk:T3`` a missing row refuses too — absence is
    not clearance.
    """

    token = (
        token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    )
    env = {**os.environ, "GH_REPO": repo, "GH_TOKEN": token}
    try:
        result = subprocess.run(  # noqa: S603  # fixed argv list, shell disabled, no untrusted interpolation
            [
                sys.executable,
                str(merge_gate),
                "--veto-only",
                "--require-security-row",
                "--pr",
                str(pr),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - IO
        return [f"cannot run {merge_gate}: {exc}"]
    if result.returncode == 0:
        return []
    detail = (result.stdout or result.stderr or "").strip().splitlines()
    if not detail:
        return [f"security row: exit {result.returncode}"]
    # The gate owns the wording: its row refusals already begin with
    # ``security row:`` (or ``security row at …``), and prefixing again reads
    # as two separate complaints.
    return [detail[-1]]


DEFAULT_BRANCH = "main"


def _ruleset_applies_to_default(ruleset: dict[str, Any]) -> bool:
    """Whether a ruleset's ref condition covers the default branch.

    GitHub encodes ``main`` as ``refs/heads/main``, ``~DEFAULT_BRANCH`` or
    ``~ALL``; a ruleset with no condition covers every ref. An id-only include
    (a name GitHub does not document) is not the default branch.
    """

    conditions = ruleset.get("conditions") or {}
    ref_name = conditions.get("ref_name") or {}
    include = ref_name.get("include") or []
    if not include:
        return True
    wanted = {str(item).casefold() for item in include}
    return bool(
        wanted & {"~default_branch", "~all", "main", "refs/heads/main"}
    )


def required_contexts(
    protection: object, rulesets: object
) -> list[str]:
    """The required check contexts: branch protection **union** every active ruleset.

    `#567`: the read used to be protection **or** rulesets. A ruleset-only
    context (the `chief-merge-authorization` fence) was invisible whenever the
    protection read succeeded, so a green checker met a red GitHub at
    ``gh pr merge``. Order follows protection first, then rulesets, so the
    refusal list is stable and a test can compare it.
    """

    names: list[str] = []

    def add(value: object) -> None:
        text = str(value or "").strip()
        if text and text not in names:
            names.append(text)

    if isinstance(protection, dict):
        checks = protection.get("required_status_checks") or {}
        if isinstance(checks, dict):
            for context in checks.get("contexts") or []:
                add(context)
            for row in checks.get("checks") or []:
                if isinstance(row, dict):
                    add(row.get("context"))

    for ruleset in rulesets or []:
        if not isinstance(ruleset, dict):
            continue
        if str(ruleset.get("enforcement") or "").casefold() != "active":
            continue
        if str(ruleset.get("target") or "branch").casefold() != "branch":
            continue
        if not _ruleset_applies_to_default(ruleset):
            continue
        for rule in ruleset.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            if str(rule.get("type") or "").casefold() != "required_status_checks":
                continue
            parameters = rule.get("parameters") or {}
            for row in parameters.get("required_status_checks") or []:
                add(row.get("context") if isinstance(row, dict) else row)
            for context in parameters.get("contexts") or []:
                add(context)
    return names


def check_run_names(payload: object) -> set[str]:
    """Every check-run name reported for the head, whatever its status.

    Existence is this function's question; ``merge_gate_status.py`` owns greenness.
    Counting a queued run as present keeps the two refusals from disagreeing: a
    missing context is named here, a red one is named there.
    """

    names: set[str] = set()
    if not isinstance(payload, dict):
        return names
    for run in payload.get("check_runs") or []:
        if not isinstance(run, dict):
            continue
        name = str(run.get("name") or "").strip()
        if name:
            names.add(name)
    return names


def missing_contexts(required: list[str], present: set[str]) -> list[str]:
    """The required contexts with neither a run nor a status at the head."""

    return [name for name in required if name not in present]


def commit_status_rows(payload: object) -> list[dict[str, str]]:
    """One row per commit status at the head: context, creator, state (#607).

    ``context`` alone answers "is the name present"; it cannot answer "who
    posted it". The ruleset fence is a commit status, and any account with
    ``statuses:write`` can post one, so the fence's provenance has to be read
    from the payload rather than assumed from its name.
    """

    rows: list[dict[str, str]] = []
    if not isinstance(payload, dict):
        return rows
    for row in payload.get("statuses") or []:
        if not isinstance(row, dict):
            continue
        context = str(row.get("context") or "").strip()
        if not context:
            continue
        creator = row.get("creator")
        creator = creator if isinstance(creator, dict) else {}
        rows.append(
            {
                "context": context,
                "creator_login": str(creator.get("login") or "").strip(),
                "creator_type": str(creator.get("type") or "").strip(),
                "state": str(row.get("state") or "").strip(),
            }
        )
    return rows


def commit_status_names(payload: object) -> set[str]:
    """Every commit-status context reported for the head.

    ``chief-merge-authorization`` is a commit *status* posted by the merge
    authorization app, not a check run. Reading ``/check-runs`` alone made it
    look absent at heads that carry it (``f291b2fe``, ``892d15cd``, ``83f3a477``),
    so ``merge-pr.sh`` would have refused every PR even after Chief signed
    (#559 R1).
    """

    return {row["context"] for row in commit_status_rows(payload)}


def _ruleset_details(repo: str) -> list[dict[str, Any]]:
    """Every active ruleset, with its rules inline.

    A list entry may carry ``rules`` or only metadata, in which case the rules
    are fetched by id. A 404 from ``/rulesets`` means "none configured" and is
    an empty list, not a failure.
    """

    try:
        listed = _api(repo, "/rulesets")
    except RuntimeError as exc:
        if "404" not in str(exc):
            raise
        listed = []

    details: list[dict[str, Any]] = []
    for row in listed or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("enforcement") or "").casefold() != "active":
            continue
        if isinstance(row.get("rules"), list):
            details.append(row)
            continue
        ruleset_id = row.get("id")
        if ruleset_id is None:
            continue
        detail = _api(repo, f"/rulesets/{ruleset_id}")
        if isinstance(detail, dict):
            details.append(detail)
    return details


def read_required_contexts(repo: str, head: str) -> tuple[list[str], set[str]]:
    """Read the union rules and the head's contexts over the API.

    "Present" is the union of the head's check runs and its commit statuses:
    GitHub reports the two populations separately and a required context can
    live in either (the ruleset fence is a status, the CI rows are check runs).

    A 404 from branch protection is "no protection configured", not a failure; a
    ruleset whose list entry does not embed its rules is fetched by id. Every
    other API error is raised so ``main()`` can refuse instead of merging on a
    partially read rule set.
    """

    protection: object = None
    try:
        protection = _api(repo, f"/branches/{DEFAULT_BRANCH}/protection")
    except RuntimeError as exc:
        if "404" not in str(exc):
            raise

    details = _ruleset_details(repo)

    payload = _api(repo, f"/commits/{head}/check-runs?per_page=100")
    statuses = _api(repo, f"/commits/{head}/status?per_page=100")
    return (
        required_contexts(protection, details),
        check_run_names(payload) | commit_status_names(statuses),
    )


def fence_bindings(details: object) -> list[dict[str, Any]]:
    """The ruleset-declared status contexts and the app each one is bound to.

    A ruleset's ``required_status_checks`` row carries an optional
    ``integration_id``. That id is the *only* trustworthy statement about who is
    allowed to post the context: a row without one accepts a success from any
    account with ``statuses:write``, so the fence it describes is a name, not a
    gate (#607).
    """

    bindings: list[dict[str, Any]] = []
    for ruleset in details or []:
        if not isinstance(ruleset, dict):
            continue
        if str(ruleset.get("enforcement") or "").casefold() != "active":
            continue
        for rule in ruleset.get("rules") or []:
            if not isinstance(rule, dict):
                continue
            if str(rule.get("type") or "").casefold() != "required_status_checks":
                continue
            parameters = rule.get("parameters") or {}
            for row in parameters.get("required_status_checks") or []:
                if not isinstance(row, dict):
                    continue
                context = str(row.get("context") or "").strip()
                if not context:
                    continue
                raw = row.get("integration_id")
                integration = raw if isinstance(raw, int) else None
                bindings.append(
                    {
                        "ruleset": ruleset.get("id"),
                        "context": context,
                        "integration_id": integration,
                    }
                )
    return bindings


def fence_provenance_failures(
    bindings: object, rows: object
) -> list[str]:
    """Refuse a fence status that does not come from the app the ruleset names.

    ``missing_contexts`` asks whether the name is there; this asks who put it
    there. One refusal lives here: a success posted by a user account, which is
    the exact shape of "open the fence yourself" rather than a missing piece.

    A context the ruleset declares *without* an ``integration_id`` is not a
    refusal (Lead's ``(b)`` amendment, #609). Ruleset 28843012 declares no app
    today, so failing closed there refused every merge on the repository while
    naming a setting the operator cannot fix from the gate's output. That shape
    is reported by ``fence_provenance_warnings`` instead.
    """

    failures: list[str] = []
    seen: set[str] = set()
    status_rows = [row for row in rows or [] if isinstance(row, dict)]
    for binding in bindings or []:
        if not isinstance(binding, dict):
            continue
        context = str(binding.get("context") or "").strip()
        if not context or context in seen:
            continue
        seen.add(context)
        posted = [
            row
            for row in status_rows
            if str(row.get("context") or "") == context
            and str(row.get("state") or "").casefold() == "success"
        ]
        if not posted:
            continue
        integration = binding.get("integration_id")
        if integration is None:
            continue
        for row in posted:
            creator_type = str(row.get("creator_type") or "")
            login = str(row.get("creator_login") or "unknown")
            if creator_type.casefold() == "bot" and login.endswith("[bot]"):
                continue
            failures.append(
                f"required context '{context}' was posted by {login} "
                f"({creator_type or 'unknown'}), not by the GitHub App "
                f"integration {integration} the ruleset requires"
            )
    return failures


def fence_provenance_warnings(bindings: object, rows: object) -> list[str]:
    """One warning per ruleset that declares a fence context with no app bound.

    An undeclared ``integration_id`` means GitHub accepts a success from any
    account with ``statuses:write``, so this gate can only merge on the name.
    That is worth saying out loud once per ruleset — with the ruleset id and the
    contexts — instead of refusing, because ruleset 28843012 is in exactly that
    shape today and a refusal there stops every merge at a setting this gate
    cannot read or change (#607, #609 ``(b)``).
    """

    unbound: dict[Any, list[str]] = {}
    status_rows = [row for row in rows or [] if isinstance(row, dict)]
    for binding in bindings or []:
        if not isinstance(binding, dict) or binding.get("integration_id") is not None:
            continue
        context = str(binding.get("context") or "").strip()
        if not context:
            continue
        posted = any(
            str(row.get("context") or "") == context
            and str(row.get("state") or "").casefold() == "success"
            for row in status_rows
        )
        if not posted:
            continue
        contexts = unbound.setdefault(binding.get("ruleset"), [])
        if context not in contexts:
            contexts.append(context)
    return [
        f"ruleset {ruleset_id} declares "
        + ", ".join(f"'{context}'" for context in contexts)
        + " without an integration_id, so the status provenance cannot be "
        "proven; merging on the name alone (a declared app that does not match "
        "is still refused)"
        for ruleset_id, contexts in unbound.items()
    ]


def read_fence_provenance(repo: str, head: str) -> tuple[list[str], list[str]]:
    """Read the head's statuses and the rulesets' fence bindings, then judge them.

    Returns ``(failures, warnings)``: a bound context posted by the wrong
    account refuses the merge, an unbound context is reported once per ruleset
    and the merge goes ahead. Read alongside ``read_required_contexts`` rather
    than folded into it: that function answers "which names are required and
    which are present", and this one answers "who posted the one that opens the
    fence". Threading a fourth value through the first would make every existing
    caller carry a question it does not ask.
    """

    bindings = fence_bindings(_ruleset_details(repo))
    if not bindings:
        return [], []
    payload = _api(repo, f"/commits/{head}/status?per_page=100")
    rows = commit_status_rows(payload)
    return (
        fence_provenance_failures(bindings, rows),
        fence_provenance_warnings(bindings, rows),
    )


def evaluate(
    pr: dict[str, Any],
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    labels: list[str],
    head: str,
    row_failures: Optional[list[str]] = None,
) -> list[str]:
    """Return the refusal reasons for *head*; an empty list means mergeable."""

    head = head.lower()
    failures = verdict_failures(reviews, comments, labels, head)
    if row_failures:
        failures.extend(row_failures)
    return failures


def _iso_utc(epoch: object) -> Optional[str]:
    """Render a ``X-RateLimit-Reset`` epoch as the instant an operator can read."""

    try:
        seconds = int(str(epoch).strip())
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    """Describe an HTTP refusal without turning a quota into a permission error.

    ``403`` covers both a missing scope and an empty REST bucket; only the latter
    carries ``X-RateLimit-Remaining: 0`` and a reset instant (#651).
    """

    headers = getattr(exc, "headers", None) or {}
    remaining = headers.get("X-RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset")
    detail = ""
    try:
        payload = json.loads(exc.read().decode() or "{}")
        detail = str(payload.get("message") or "").strip() if isinstance(payload, dict) else ""
    except (OSError, UnicodeDecodeError, ValueError):
        detail = ""
    if remaining == "0" or "rate limit" in detail.casefold():
        when = _iso_utc(reset)
        suffix = f"; resets at {when}" if when else ""
        return f"GitHub API rate limit exceeded (HTTP {exc.code}){suffix}"
    return f"GitHub API {exc.code}: {detail or exc.reason}"


def _api(repo: str, path: str) -> Any:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GH_TOKEN is required")
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "janus-check-verdict",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # fixed https://api.github.com URL; scheme is not caller-chosen
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_http_error_message(exc)) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API unreachable: {exc.reason}") from exc


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", help="owner/name")
    parser.add_argument("pr", type=int, help="pull request number")
    parser.add_argument(
        "--head",
        default=None,
        help="sha that was gated (default: the PR's current headRefOid)",
    )
    parser.add_argument(
        "--merge-gate",
        default=str(DEFAULT_MERGE_GATE),
        help="the merge_gate.py that owns the security row (default: the repo's)",
    )
    args = parser.parse_args(argv)

    # ``GH_REPO`` decides which repository the reused gate readers
    # (``merge_gate._reviews``, ``review_gate._issue_comments``) talk to, so the
    # positional argument has to win by assignment: a leftover value in the
    # environment would otherwise make the checker silently read another repo,
    # and a missing one raised ``KeyError`` instead of a refusal line.
    os.environ["GH_REPO"] = args.repo

    try:
        pr = _api(args.repo, f"/pulls/{args.pr}")
        # One implementation per gate: reuse the paginated readers the required
        # `review-gate`/`merge-gate` checks already own. Reading page one only
        # hid a claim past the 100th comment (a seat read as "none") and a second
        # dispatcher token on a later page (so the seat-token refusal never
        # fired); it could also prefer an older APPROVED over a newer
        # CHANGES_REQUESTED once the reviews list passed one page.
        reviews = merge_gate._reviews(str(args.pr))
        comments = review_gate._issue_comments(str(args.pr))
    except RuntimeError as exc:
        print(f"DO NOT MERGE: cannot read PR #{args.pr} in {args.repo}: {exc}")
        return 1

    head = (args.head or pr.get("head", {}).get("sha") or "").lower()
    if len(head) < 7:
        print("DO NOT MERGE: no head sha to bind the verdict to")
        return 1

    labels = [label.get("name", "") for label in pr.get("labels") or []]
    try:
        required, present = read_required_contexts(args.repo, head)
    except RuntimeError as exc:
        print(
            f"DO NOT MERGE: cannot read the required contexts for "
            f"{args.repo}@{head[:12]}: {exc}"
        )
        return 1
    try:
        fence_failures, fence_warnings = read_fence_provenance(args.repo, head)
    except RuntimeError as exc:
        print(
            f"DO NOT MERGE: cannot read the fence provenance for "
            f"{args.repo}@{head[:12]}: {exc}"
        )
        return 1
    # An unbound fence context is reported, not refused: the merge proceeds and
    # the line names the ruleset to fix. Deliberate — see read_fence_provenance.
    for warning in fence_warnings:
        print(f"WARNING: {warning}")
    row_failures = security_row_failures(args.repo, args.pr, Path(args.merge_gate))
    row_failures = [*row_failures, *fence_failures]
    row_failures = [
        *row_failures,
        *(
            f"required context '{context}' has no check run or status at {head}"
            for context in missing_contexts(required, present)
        ),
    ]
    failures = evaluate(pr, reviews, comments, labels, head, row_failures)

    for failure in failures:
        print(f"DO NOT MERGE: {failure}")
    if failures:
        return 1

    print(f"MERGE OK: {args.repo} #{args.pr} at {head[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
