from __future__ import annotations

import json
import sys
from typing import Any

REQUIRED = ("tests-ok", "review-gate", "merge-gate")


def _stamp(run: dict[str, Any]) -> str:
    return str(run.get("completed_at") or run.get("started_at") or "")


def _run_id(run: dict[str, Any]) -> int:
    """The check run's numeric id, or ``-1`` when the payload carries none.

    GitHub's check-run ids are assigned in creation order and keep growing across
    re-runs of one context, so between two runs whose ``completed_at`` is equal
    the larger id is the attempt that started later (the one a re-run produced).
    That is the second sort key ``#667`` asks for: a re-run normally lands in the
    same second as the run it replaces, and the timestamps then carry no order.
    """

    raw = run.get("id")
    if raw is None or isinstance(raw, bool):
        return -1
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw))
    except ValueError:
        return -1


def _order(run: dict[str, Any]) -> tuple[str, int, str]:
    """Total order over the runs of one context: newest last.

    ``html_url`` is the last key only so that a payload without ids still gets a
    deterministic answer instead of falling back to the order GitHub happened to
    return. Nothing here reads dict or set iteration order (``#667`` AC5).
    """

    return (_stamp(run), _run_id(run), str(run.get("html_url") or ""))


def latest_runs(
    check_runs: list[dict[str, Any]],
    required: tuple[str, ...] = REQUIRED,
) -> dict[str, dict[str, Any]]:
    """The newest run of each required context at this head.

    Newest is ``(completed_at, id)``: the timestamp is only second-granular, so
    two runs of one context routinely tie, and a payload-order tie-break let one
    head read green or red depending on the page GitHub returned (``#667``).
    """

    latest: dict[str, dict[str, Any]] = {}
    keys: dict[str, tuple[str, int, str]] = {}
    for run in check_runs:
        name = run.get("name")
        if name not in required:
            continue
        key = _order(run)
        if name not in keys or key > keys[name]:
            keys[name] = key
            latest[name] = {**run, "_stamp": key[0]}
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
        runs.sort(key=_order)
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
    # Sorted, not payload order: two of the same fact must print the same lines
    # (``#667`` AC1/AC5), and a refusal line's position is part of the output.
    failed = sorted(
        (
            (name, run)
            for name, run in latest.items()
            if run.get("conclusion") != "success"
        ),
        key=lambda item: item[0],
    )
    return missing, failed


def foreign_head(
    check_runs: list[dict[str, Any]], head: str
) -> list[dict[str, Any]]:
    """Runs the payload attributes to a head other than *head* (#557 AC10).

    The call is scoped to the commit, so a run carrying another ``head_sha`` is
    an inconsistent payload: counting it would let a green result from an older
    head stand in for this one. A run with no ``head_sha`` is left alone rather
    than assumed foreign, because the operator path and older fixtures supply
    rows without one.
    """

    if not head:
        return []
    return [
        run
        for run in check_runs
        if str(run.get("head_sha") or "") not in ("", head)
    ]


def main() -> None:
    payload = json.load(sys.stdin)
    if isinstance(payload, list):
        check_runs = payload
    else:
        check_runs = payload.get("check_runs", [])
    head = sys.argv[1] if len(sys.argv) > 1 else ""
    foreign = foreign_head(check_runs, head)
    if foreign:
        for run in foreign:
            print(
                f"{run.get('name')}: check run is at head "
                f"{str(run.get('head_sha'))[:12]}, not {head[:12]}; a result from "
                "another head does not count"
            )
        raise SystemExit(1)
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
                    attempt_id = _run_id(attempt)
                    # The id is the only handle `gh run rerun` accepts, and on a
                    # same-second tie it is also the evidence of which attempt
                    # is later (``#667`` AC3).
                    ident = f" (id={attempt_id})" if attempt_id >= 0 else ""
                    print(
                        f"  {attempt.get('conclusion')} {_stamp(attempt)} "
                        f"{attempt.get('html_url') or ''}{ident}"
                    )
                print(
                    f"{name}: re-run the failing run, not the green one — "
                    f"`gh run rerun <id>` takes the id of the run that failed"
                )
        raise SystemExit(1)
    print(f"latest required checks are green on {head[:7]}")


if __name__ == "__main__":
    main()
