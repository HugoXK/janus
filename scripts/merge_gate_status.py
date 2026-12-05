from __future__ import annotations

import json
import sys
from typing import Any

REQUIRED = ("tests-ok", "review-gate", "merge-gate")


def _stamp(run: dict[str, Any]) -> str:
    return str(run.get("completed_at") or run.get("started_at") or "")


def latest_runs(
    check_runs: list[dict[str, Any]],
    required: tuple[str, ...] = REQUIRED,
) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for run in check_runs:
        name = run.get("name")
        if name not in required:
            continue
        stamp = _stamp(run)
        current = latest.get(name)
        if current is None or stamp > str(current.get("_stamp") or ""):
            latest[name] = {**run, "_stamp": stamp}
    return latest


def runs_by_context(
    check_runs: list[dict[str, Any]],
    required: tuple[str, ...] = REQUIRED,
) -> dict[str, list[dict[str, Any]]]:
    """Every run of each required context at this head, oldest first.

    The list keeps every conclusion, not just the latest: two runs of one
    context at one head is the mode where a green attempt and a red attempt
    coexist because a re-run was started from the wrong run (`gh run rerun
    <green-id> --failed` re-runs the green one and leaves the red in place).
    """

    grouped: dict[str, list[dict[str, Any]]] = {}
    for run in check_runs:
        name = run.get("name")
        if name not in required:
            continue
        grouped.setdefault(name, []).append(run)
    for runs in grouped.values():
        runs.sort(key=_stamp)
    return grouped


def duplicate_contexts(
    check_runs: list[dict[str, Any]],
    required: tuple[str, ...] = REQUIRED,
) -> list[str]:
    """Required contexts carrying two different conclusions at this head."""

    return sorted(
        name
        for name, runs in runs_by_context(check_runs, required).items()
        if len({run.get("conclusion") for run in runs}) > 1
    )


def evaluate(
    check_runs: list[dict[str, Any]],
    required: tuple[str, ...] = REQUIRED,
) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
    latest = latest_runs(check_runs, required)
    missing = [name for name in required if name not in latest]
    failed = [
        (name, run)
        for name, run in latest.items()
        if run.get("conclusion") != "success"
    ]
    return missing, failed


def main() -> None:
    payload = json.load(sys.stdin)
    if isinstance(payload, list):
        check_runs = payload
    else:
        check_runs = payload.get("check_runs", [])
    head = sys.argv[1] if len(sys.argv) > 1 else ""
    missing, failed = evaluate(check_runs)
    if missing:
        print("missing required checks: " + ", ".join(missing))
        raise SystemExit(1)
    if failed:
        grouped = runs_by_context(check_runs)
        duplicates = set(duplicate_contexts(check_runs))
        for name, run in failed:
            print(
                f"{name}: {run.get('status')}/{run.get('conclusion')} "
                f"{run.get('html_url') or ''}"
            )
            if name in duplicates:
                # Name every conclusion: "not green" sent operators to re-run the
                # run that was already green, which re-runs the green attempt and
                # leaves the red one in place.
                print(f"{name}: {len(grouped[name])} conclusions at this head:")
                for attempt in grouped[name]:
                    print(
                        f"  {attempt.get('conclusion')} {_stamp(attempt)} "
                        f"{attempt.get('html_url') or ''}"
                    )
                print(
                    f"{name}: re-run the failing run, not the green one — "
                    f"`gh run rerun <id>` takes the id of the run that failed"
                )
        raise SystemExit(1)
    print(f"latest required checks are green on {head[:7]}")


if __name__ == "__main__":
    main()
