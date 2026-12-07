#!/usr/bin/env python3
"""Refuse a new skip in the mcp-gated suite (#559 item 6).

`pytest.importorskip("mcp")` lets a file pass without running when the extra is
absent. The `mcp` CI job runs every gated file and passes its log here, so a
skip count above the documented baseline is a failing diff, not a silent pass.

Usage: ``scripts/mcp_skip_baseline.py mcp.log --baseline 5``.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SKIP_RE = re.compile(r"(\d+)\s+skipped")
# A pytest summary ends in `in <duration>`; a run that was cut off has progress
# lines but no summary. Matching the whole line keeps a bare `176 passed` from
# counting as "no summary", and a summary with no skip clause is zero skips.
SUMMARY_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b"
    r".*\bin\s+\d+(?:\.\d+)?s\b"
)


def skipped_count(text: str) -> int | None:
    summary = None
    for line in reversed(text.splitlines()):
        if SUMMARY_RE.search(line):
            summary = line
            break
    if summary is None:
        return None
    matches = SKIP_RE.findall(summary)
    return int(matches[-1]) if matches else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--baseline", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        text = args.log.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"mcp skips: cannot read {args.log}: {exc}", file=sys.stderr)
        return 1
    count = skipped_count(text)
    if count is None:
        print(
            f"mcp skips: no pytest summary in {args.log}; "
            "the suite did not run to completion",
            file=sys.stderr,
        )
        return 1
    if count > args.baseline:
        print(
            f"mcp skips grew: {count} > documented baseline {args.baseline}; "
            "a new skip must be fixed, not baselined",
            file=sys.stderr,
        )
        return 1
    print(f"mcp skips: {count} (documented baseline {args.baseline})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
