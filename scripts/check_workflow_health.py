#!/usr/bin/env python3
"""Offline health check for scheduled GitHub Actions workflows (#979).

The script reads the JSON payload of
``gh api repos/<owner>/<repo>/actions/workflows`` from a file path argument or
stdin and reports scheduled workflows whose ``state`` is ``disabled_manually``.
It is standard-library only and never calls the network: the caller fetches the
payload, the script checks it.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The Actions workflows API payload does not carry trigger descriptors, so the
# repository's scheduled workflows are identified by path. A test keeps this
# tuple in sync with the ``on: schedule:`` triggers in .github/workflows/.
SCHEDULED_WORKFLOWS = (
    ".github/workflows/nightly.yml",
    ".github/workflows/secret-canary.yml",
    ".github/workflows/security.yml",
    ".github/workflows/weekly-release.yml",
)
DISABLED_MANUALLY = "disabled_manually"


@dataclass(frozen=True)
class WorkflowHealth:
    ok: bool
    disabled: tuple[tuple[str, str], ...]
    errors: tuple[str, ...]
    exit_code: int


def _input_error(message: str) -> WorkflowHealth:
    return WorkflowHealth(
        ok=False,
        disabled=(),
        errors=(message,),
        exit_code=2,
    )


def check_workflow_health(payload: Any) -> WorkflowHealth:
    """Check one Actions workflows JSON payload; return the verdict and exit code.

    Exit code 2 marks an invalid payload (not an object, no ``workflows`` list,
    malformed workflow entries); exit code 1 marks at least one scheduled
    workflow in the ``disabled_manually`` state; exit code 0 means no scheduled
    workflow is disabled.
    """

    if not isinstance(payload, dict):
        return _input_error("workflow payload must be a JSON object")

    workflows = payload.get("workflows")
    if not isinstance(workflows, list):
        return _input_error("workflow payload has no workflows list")

    disabled: list[tuple[str, str]] = []
    for index, workflow in enumerate(workflows):
        if not isinstance(workflow, dict):
            return _input_error(f"workflow entry {index} is not a JSON object")
        name = workflow.get("name")
        path = workflow.get("path")
        state = workflow.get("state")
        if not all(isinstance(value, str) for value in (name, path, state)):
            return _input_error(
                f"workflow entry {index} must have string name, path and state"
            )
        if path in SCHEDULED_WORKFLOWS and state == DISABLED_MANUALLY:
            disabled.append((name, path))

    disabled_tuple = tuple(sorted(disabled))
    ok = not disabled_tuple
    return WorkflowHealth(
        ok=ok,
        disabled=disabled_tuple,
        errors=(),
        exit_code=0 if ok else 1,
    )


def format_text(result: WorkflowHealth) -> str:
    if result.errors:
        return "\n".join(f"error: {message}" for message in result.errors)
    if result.ok:
        return "ok: no scheduled workflow is disabled_manually"
    lines = ["disabled scheduled workflow:"]
    lines.extend(f"  {name} ({path})" for name, path in result.disabled)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="read the workflows JSON payload from PATH instead of stdin",
    )
    parser.add_argument(
        "--file",
        dest="file",
        metavar="PATH",
        help="same as the positional PATH argument",
    )
    args = parser.parse_args(argv)

    if args.path is not None and args.file is not None:
        result = _input_error("give the payload file as PATH or --file, not both")
        print(format_text(result), file=sys.stderr)
        return result.exit_code

    source = args.file if args.file is not None else args.path
    try:
        if source is None:
            text = sys.stdin.read()
        else:
            text = Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        result = _input_error(f"cannot read workflow payload: {exc}")
        print(format_text(result), file=sys.stderr)
        return result.exit_code

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        result = _input_error(f"invalid JSON: {exc}")
        print(format_text(result), file=sys.stderr)
        return result.exit_code

    result = check_workflow_health(payload)
    if result.errors:
        print(format_text(result), file=sys.stderr)
    else:
        print(format_text(result))
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
