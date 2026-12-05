#!/usr/bin/env python3
"""Report a card that more than one open PR claims with ``Fixes #N`` (#515).

A collision is mechanically decidable: the same ``Fixes #<n>`` line appears in
two open pull requests. That is what happened twice on 2026-12-05 — ``#480`` and
``#482`` both said ``Fixes #454`` 94 seconds apart, and one of them closed
unmerged; ``#476``/``#483``/``#484`` all covered ``#413`` — and nothing in the
repository noticed, because the labels, the gates and the review seats each see
one PR at a time.

This script reads the open PR list and prints one line per collision::

    n=480 n=482 fixes=#454

The line names every PR that claims the card, in ascending order, and the card
the claims share. ``Refs #N`` is deliberately ignored: a stacked slice is a
legitimate use of ``Refs``.

Exit codes: ``0`` no collision, ``1`` at least one collision, ``2`` the open-PR
list could not be read or understood (a failed lookup never reports ``0``).

This script is **not** a gate. It is not wired into ``merge-pr.sh``,
``merge_gate.py``, ``review_gate.py`` or any CI workflow; making it one is a
gate change that needs the Owner's signature, so there is no half-open switch
here to flip by accident.

Usage::

    scripts/check_dup_carrier.py --repo owner/name [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence

API_ROOT = "https://api.github.com"
PER_PAGE = 100

#: One ``Fixes`` keyword and the ``#n`` run that follows it: the repo's pack
#: format writes ``Fixes #413, #353 and #411``, so the continuation is part of
#: the claim. ``Refs`` never matches because the keyword is required.
FIXES_RE = re.compile(
    r"\bfixes\b\s*(#\d+(?:\s*(?:,|and|&|\+)\s*#\d+)*)",
    re.IGNORECASE,
)
NUMBER_RE = re.compile(r"#(\d+)")

NOT_A_GATE = (
    "Exit codes: 0 no collision, 1 collision(s), 2 the open-PR list could not be "
    "read or understood. Not a gate: this script is not wired into merge-pr.sh, "
    "merge_gate.py, review_gate.py or CI; turning it into one is a gate change "
    "that needs the Owner's signature."
)


class ApiError(RuntimeError):
    """The open-PR list could not be read or understood."""


def parse_fixes(body: str | None) -> set[int]:
    """Return the card numbers *body* claims with ``Fixes #n``, in any case.

    A number repeated in one body is one claim; ``Refs #n`` and a bare ``#n``
    are not claims and are ignored.
    """
    if not body:
        return set()
    cards: set[int] = set()
    for match in FIXES_RE.finditer(body):
        cards.update(int(number) for number in NUMBER_RE.findall(match.group(1)))
    return cards


def collisions(pulls: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return one entry per card claimed by two or more of *pulls*.

    Each entry is ``{"cards": [<pr numbers, ascending>], "fixes": <card>}``,
    ordered by card number so the output is deterministic.
    """
    carriers: dict[int, set[int]] = {}
    for index, item in enumerate(pulls):
        if not isinstance(item, Mapping):
            raise ApiError(f"unexpected payload: item {index} is not an object")
        number = item.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise ApiError(f"unexpected payload: no 'number' in item {index}")
        body = item.get("body")
        if body is not None and not isinstance(body, str):
            # A body that is not text would either crash the parser or, worse,
            # be skipped silently; refuse the payload instead of reading it clean.
            raise ApiError(f"unexpected payload: body of PR {number} is not a string")
        for card in parse_fixes(body):
            carriers.setdefault(card, set()).add(number)

    return [
        {"cards": sorted(prs), "fixes": card}
        for card, prs in sorted(carriers.items())
        if len(prs) > 1
    ]


def _get_json(url: str, token: str) -> Any:
    request = urllib.request.Request(  # noqa: S310  # fixed https://api.github.com URL, never a caller-chosen scheme
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "janus-check-dup-carrier",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # fixed https://api.github.com URL, never a caller-chosen scheme
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise ApiError(f"GitHub API {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"GitHub API unreachable: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise ApiError(f"unexpected payload: {exc}") from exc


def fetch_open_pulls(repo: str) -> list[dict[str, Any]]:
    """Read every open PR of *repo*, one page at a time."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ApiError("GH_TOKEN is required")

    pulls: list[dict[str, Any]] = []
    page = 1
    while True:
        payload = _get_json(
            f"{API_ROOT}/repos/{repo}/pulls?state=open&per_page={PER_PAGE}&page={page}",
            token,
        )
        if not isinstance(payload, list):
            raise ApiError("unexpected payload: expected a list of open PRs")
        pulls.extend(payload)
        if len(payload) < PER_PAGE:
            return pulls
        page += 1


def main(
    argv: Sequence[str] | None = None,
    *,
    fetch: Callable[[str], list[dict[str, Any]]] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="check_dup_carrier.py",
        description=__doc__.splitlines()[0],
        epilog=NOT_A_GATE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME", help="repository to inspect")
    parser.add_argument(
        "--json",
        action="store_true",
        help='machine-readable report: {"collisions": [{"cards": [...], "fixes": n}], "prs": m}',
    )
    args = parser.parse_args(argv)

    try:
        pulls = (fetch or fetch_open_pulls)(args.repo)
        found = collisions(pulls)
    except ApiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        report = {"collisions": found, "prs": len(pulls)}
        print(json.dumps(report, sort_keys=True))
        return 1 if found else 0

    for entry in found:
        numbers = " ".join(f"n={number}" for number in entry["cards"])
        print(f"{numbers} fixes=#{entry['fixes']}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
