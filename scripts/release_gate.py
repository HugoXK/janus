#!/usr/bin/env python3
"""Refuse a release tag unless ``tests-ok`` is green on its commit (#689).

``release.yml`` used to publish a tag as soon as the version files matched,
without reading the suite that ``ci.yml`` starts on the same tag push. This
script is the release-side gate: it reads the check runs for the tag's commit
and refuses a missing, unfinished or failed ``tests-ok`` by name.

The read is one page of the existing check-runs API with the job token; the
gate job needs ``checks: read`` and nothing wider.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Optional

CHECK_NAME = "tests-ok"


def latest_check(
    runs: Iterable[dict[str, Any]], name: str = CHECK_NAME
) -> Optional[dict[str, Any]]:
    """The newest run of *name* at this head, or ``None`` when none exists."""

    matching = [run for run in runs if run.get("name") == name]
    return max(
        matching,
        key=lambda run: str(run.get("completed_at") or run.get("started_at") or ""),
        default=None,
    )


def refusal(runs: Iterable[dict[str, Any]], name: str = CHECK_NAME) -> Optional[str]:
    """The reason a release must stop, or ``None`` when *name* is green."""

    run = latest_check(runs, name)
    if run is None:
        return f"{name} has no check run at this head; refusing to publish"
    status = run.get("status")
    if status != "completed":
        return f"{name} is {status or 'queued'}, not completed; refusing to publish"
    conclusion = run.get("conclusion")
    if conclusion != "success":
        return f"{name} concluded {conclusion or 'without a conclusion'}; refusing to publish"
    return None


def fetch_check_runs(repo: str, head: str, token: str) -> list[dict[str, Any]]:
    """Read the first page of check runs for *head* with the job token."""

    url = f"https://api.github.com/repos/{repo}/commits/{head}/check-runs?per_page=100&filter=all"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "janus-release-gate",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310  # fixed https://api.github.com URL; scheme is not caller-chosen
        payload = json.load(response)
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        raise ValueError("check-runs response has no check_runs list")
    return runs


def main(
    argv: Optional[list[str]] = None,
    *,
    fetch: Callable[[str, str, str], list[dict[str, Any]]] = fetch_check_runs,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--head", required=True, help="40-character commit sha")
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("release gate: GH_TOKEN is required", file=sys.stderr)
        return 2
    if len(args.head) != 40:
        print(
            f"release gate: head must be a full 40-character sha, got {args.head!r}",
            file=sys.stderr,
        )
        return 2

    try:
        runs = fetch(args.repo, args.head, token)
    except (urllib.error.URLError, ValueError, OSError) as exc:
        print(f"release gate: cannot read check runs: {exc}", file=sys.stderr)
        return 2

    reason = refusal(runs)
    if reason is not None:
        print(f"::error::{reason}", file=sys.stderr)
        print(f"release gate: {reason}", file=sys.stderr)
        return 1
    print(f"release gate: {CHECK_NAME} is green at {args.head}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
